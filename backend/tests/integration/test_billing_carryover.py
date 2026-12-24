"""Durable carryover: real transactions/Redis, simulated Stripe failure boundaries."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import stripe
from sqlalchemy import delete, func, select, update

from app.infrastructure.db.engine import async_session_factory
from app.infrastructure.db.models import BillingReportModel, DecisionUsageModel, MinerPolicyModel, UsageRecordModel
from app.infrastructure.db.repositories import decision_usage_repo
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.billing_report_repo import BillingReportRepository
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.queue.tasks import _check_closed_billing_period, _dispatch_billing_reports
from app.services.billing_reporting_service import BillingReportingService
from app.services.billing_service import BillingService, get_billing_overview
from app.services.usage_service import UsageService

from .conftest import TEST_ORG_ID, TEST_PROJECT_ID
from . import test_stripe_webhooks as webhook_helpers
from .test_stripe_webhooks import _dahlia_invoice, _event

# Reuse the same signed-HTTP fixtures without duplicating their setup/cleanup.
deliver = webhook_helpers.deliver
paid_subscription = webhook_helpers.paid_subscription
redis_client = webhook_helpers.redis_client
stub_stripe_subscription = webhook_helpers.stub_stripe_subscription
_drop_pooled_redis_connections = webhook_helpers._drop_pooled_redis_connections


@pytest.fixture
def fake_stripe(monkeypatch):
    """Simulate cached requests, recording immutable params and resulting items."""
    accepted = {}
    calls = []

    def create(**params):
        calls.append(deepcopy(params))
        key = params["idempotency_key"]
        if key in accepted:
            assert accepted[key][0] == params
            return accepted[key][1]
        item = SimpleNamespace(
            id=f"ii_{len(accepted)}", metadata=params["metadata"], amount=params["amount"], currency="usd"
        )
        accepted[key] = (deepcopy(params), item)
        return item

    monkeypatch.setattr(stripe.InvoiceItem, "create", create)
    monkeypatch.setattr(
        stripe.InvoiceItem,
        "list",
        lambda **kw: SimpleNamespace(auto_paging_iter=lambda: iter([v[1] for v in accepted.values()])),
    )
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **kw: SimpleNamespace(status="draft"))
    return SimpleNamespace(create=create, accepted=accepted, calls=calls)


async def _stage(session, bounds, *, count=101_000, trace_evals=0, session_evals=0, invoice=None):
    repo = BillingRepository(session)
    await repo.upsert_usage_counters(
        TEST_ORG_ID, *bounds, trace_count=count, trace_eval_count=trace_evals, session_eval_count=session_evals
    )
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    report = await BillingReportingService(session).stage(sub, bounds[0], invoice_id=invoice)
    await session.commit()
    return report


async def _reports(session):
    session.expire_all()
    return list((await session.execute(select(BillingReportModel).order_by(BillingReportModel.created_at))).scalars())


async def _reserve(ledger, sub, kind, *, at=None):
    scan, lease = uuid4().hex, uuid4()
    assert await ledger.reserve(
        project=TEST_PROJECT_ID,
        sub=sub,
        kind=kind,
        origin="live",
        scan_id=scan,
        lease=lease,
        now=at or sub.current_period_end - timedelta(seconds=20),
        expires=sub.current_period_end + timedelta(minutes=1),
        cap=None,
    )
    return scan, lease


async def test_custom_cancel_keeps_live_authorizations_and_existing_report(
    db_session, paid_subscription, deliver, fake_stripe, monkeypatch
):
    start, end = paid_subscription
    cutoff = start + timedelta(days=14)
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID, state="LIMITED", reason="project_cap", retry_at=end))
    await db_session.flush()
    ledger = DecisionLedger(db_session)
    scan, lease = await _reserve(ledger, sub, "trace", at=start)
    promised = await _stage(db_session, paid_subscription)
    change = webhook_helpers._live_subscription(monkeypatch, start, cutoff, cancel_at=int(cutoff.timestamp()))
    assert (await deliver(_event("customer.subscription.updated", change))).status_code == 200
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    hold = await db_session.get(DecisionUsageModel, scan)
    assert hold.period_end == hold.expires_at == cutoff
    assert (await db_session.get(MinerPolicyModel, TEST_PROJECT_ID)).retry_at == cutoff
    assert await ledger.settle(TEST_PROJECT_ID, sub, scan, lease, cutoff - timedelta(seconds=1))
    await db_session.commit()
    assert await BillingReportingService(db_session).deliver(promised.id)
    assert fake_stripe.calls == [promised.requests["events"]]
    [row] = await repo.list_usage_history(TEST_ORG_ID)
    assert not row.billed and row.period_end == cutoff and row.miner_events == 1


async def test_cycle_reset_failure_rolls_back_usage_reports_and_authorizations(
    db_session, paid_subscription, deliver, redis_client, fake_stripe, monkeypatch
):
    from app.registry.exceptions import ConflictError

    start, end = paid_subscription
    cutoff = start + timedelta(days=13)
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID))
    await db_session.flush()
    scan, _ = await _reserve(DecisionLedger(db_session), sub, "trace", at=start)
    await db_session.commit()
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 101_000})
    change = webhook_helpers._live_subscription(
        monkeypatch, cutoff, cutoff + timedelta(days=31), billing_cycle_anchor=int(cutoff.timestamp())
    )
    body = _event("customer.subscription.updated", change)

    async def fail_before_open(*args, **kwargs):
        raise ConflictError("Interrupted before opening the next window.")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(BillingRepository, "advance_period", fail_before_open)
        assert (await deliver(body)).status_code == 409
    [usage] = await repo.list_usage_history(TEST_ORG_ID)
    assert usage.period_end == end and not usage.billed
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).current_period_end == end
    assert (await db_session.get(DecisionUsageModel, scan)).status == "reserved"
    assert not await _reports(db_session) and not fake_stripe.calls
    assert (await deliver(body)).status_code == 200
    assert (await db_session.get(DecisionUsageModel, scan)).status == "released"
    assert len(await BillingReportRepository(db_session).pending_ids()) == 1


async def test_simultaneous_cycle_resets_reserve_one_overage(
    db_session, paid_subscription, deliver, redis_client, fake_stripe, monkeypatch
):
    """Both events read the old subscription. Retry the stale read after the first commit."""
    start, _ = paid_subscription
    cutoff = start + timedelta(days=14)
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 101_000})
    change = webhook_helpers._live_subscription(
        monkeypatch, cutoff, cutoff + timedelta(days=31), billing_cycle_anchor=int(cutoff.timestamp())
    )
    events = [_event("customer.subscription.updated", change) for _ in range(2)]
    barrier = asyncio.Barrier(2)
    original = BillingService._still_current

    async def simultaneous_read(self, sub, subscription_id):
        await barrier.wait()
        return await original(self, sub, subscription_id)

    with monkeypatch.context() as race:
        race.setattr(BillingService, "_still_current", simultaneous_read)
        async with asyncio.timeout(10):
            responses = await asyncio.gather(*(deliver(event) for event in events))
    statuses = [r.status_code for r in responses]
    assert sorted(statuses) == [200, 500]
    assert (await deliver(events[statuses.index(500)])).status_code == 200
    current, old = await BillingRepository(db_session).list_usage_history(TEST_ORG_ID)
    assert old.period_end == cutoff == current.period_start and old.billed and not current.billed
    reports = await BillingReportRepository(db_session).list_for_usage(old.id)
    assert sorted(report.status for report in reports) == ["cycle_reset", "pending"]
    [pending] = await BillingReportRepository(db_session).pending_ids()
    assert await BillingReportingService(db_session).deliver(pending)
    assert [c["amount"] for c in fake_stripe.calls] == [400]


@pytest.mark.parametrize(
    "order", list(permutations(["invoice.created", "invoice.paid", "customer.subscription.updated"]))
)
@pytest.mark.parametrize("reason", ["subscription_update", "subscription_cycle"])
async def test_paid_cycle_reset_carries_usage_once_and_preserves_next_allowance(
    db_session, paid_subscription, deliver, redis_client, fake_stripe, monkeypatch, reason, order
):
    start, end = paid_subscription
    cutoff = start + timedelta(days=13)
    next_end = cutoff + timedelta(days=31)
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID, state="LIMITED", reason="project_cap", retry_at=end))
    await db_session.flush()
    ledger = DecisionLedger(db_session)
    settled, lease = await _reserve(ledger, sub, "trace", at=start)
    assert await ledger.settle(TEST_PROJECT_ID, sub, settled, lease, start + timedelta(seconds=1))
    unfinished, _ = await _reserve(ledger, sub, "session", at=cutoff - timedelta(seconds=5))
    await db_session.commit()
    # This hold would still be live under the original period.
    clock = MagicMock()
    clock.now.return_value = cutoff
    monkeypatch.setattr(decision_usage_repo, "datetime", clock)
    key = UsageService._usage_key(TEST_ORG_ID, start)
    await redis_client.hset(key, mapping={"traces": 100_999})
    change = webhook_helpers._live_subscription(
        monkeypatch, cutoff, next_end, billing_cycle_anchor=int(cutoff.timestamp())
    )
    invoice = _dahlia_invoice(billing_reason=reason, period_end=int(cutoff.timestamp()))
    events = {
        "invoice.created": {**invoice, "status": "draft"},
        "invoice.paid": invoice,
        "customer.subscription.updated": change,
    }
    for name in order * 2:
        assert (await deliver(_event(name, events[name]))).status_code == 200
    current, old = await repo.list_usage_history(TEST_ORG_ID)
    assert old.billed and old.period_end == cutoff and old.stripe_invoice_id == invoice["id"]
    assert old.miner_events == 1 and sum(old.counts.values()) == 101_000
    assert current.period_start == cutoff and current.period_end == next_end
    assert not current.billed and sum(current.counts.values()) == 0
    assert (await db_session.get(DecisionUsageModel, unfinished)).status == "released"
    assert (await db_session.get(DecisionUsageModel, settled)).status == "settled"
    assert (await db_session.get(MinerPolicyModel, TEST_PROJECT_ID)).retry_at == cutoff
    assert (await ledger.meter(TEST_PROJECT_ID, start)).reserved == 0
    await db_session.commit()
    reports = BillingReportRepository(db_session)
    if order[0] == "invoice.created":
        assert not await reports.pending_ids()
        assert fake_stripe.calls[0]["invoice"] == invoice["id"]
    else:
        [pending] = await reports.pending_ids()
        assert await BillingReportingService(db_session).deliver(pending)
        assert "invoice" not in fake_stripe.calls[0]
    assert [c["amount"] for c in fake_stripe.calls] == [400]
    assert fake_stripe.calls[0]["period"]["end"] == int(cutoff.timestamp())
    [closure] = await reports.recent_closures(datetime.now(timezone.utc) - timedelta(days=1))
    assert closure[:3] == (TEST_ORG_ID, start, cutoff)
    await redis_client.hincrby(key, "traces", 500)
    for _ in range(2):
        await _check_closed_billing_period(str(TEST_ORG_ID), start.isoformat(), cutoff.isoformat(), str(closure[3]))
    [delta] = await reports.pending_ids()
    assert await BillingReportingService(db_session).deliver(delta)
    assert [c["amount"] for c in fake_stripe.calls] == [400, 200]
    assert not await reports.pending_ids()
    assert (await repo.get_current_usage_record(TEST_ORG_ID, cutoff)).trace_count == 0


@pytest.mark.parametrize(
    "order", list(permutations(["invoice.created", "invoice.paid", "customer.subscription.updated"]))
)
async def test_mixed_usage_closes_once_in_every_renewal_order(
    db_session, paid_subscription, stub_stripe_subscription, deliver, redis_client, fake_stripe, order, monkeypatch
):
    """Use real reservations and Redis counters. Only Stripe delivery is simulated."""
    start, end = paid_subscription
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID))
    await db_session.flush()
    ledger = DecisionLedger(db_session)
    for kind in ("trace", "session"):
        scan, lease = await _reserve(ledger, sub, kind)
        args = TEST_PROJECT_ID, sub, scan, lease, end - timedelta(seconds=1)
        assert await ledger.settle(*args)
        assert not await ledger.settle(*args)
    expired, _ = await _reserve(ledger, sub, "trace")
    await db_session.commit()
    clock = MagicMock()
    clock.now.return_value = end
    monkeypatch.setattr(decision_usage_repo, "datetime", clock)

    # The two published scans bring 100,998 other events up to 101,000.
    await redis_client.hset(
        UsageService._usage_key(TEST_ORG_ID, start),
        mapping={"traces": 99_000, "trace_evals": 1_000, "session_evals": 998},
    )
    invoice = _dahlia_invoice()
    subscription = webhook_helpers._subscription_updated(*stub_stripe_subscription)
    for name in order:
        if name == "customer.subscription.updated":
            obj = subscription
        else:
            obj = {**invoice, "status": "draft" if name == "invoice.created" else "paid"}
        assert (await deliver(_event(name, obj))).status_code == 200
    # Replay with a fresh Stripe event ID, bypassing the route's event deduplication.
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    for report_id in await BillingReportRepository(db_session).pending_ids():
        assert await BillingReportingService(db_session).deliver(report_id)

    assert len(fake_stripe.calls) == 1
    charge = fake_stripe.calls[0]
    assert charge["amount"] == 400 and charge["metadata"]["category"] == "events"
    assert charge["period"] == {"start": int(start.timestamp()), "end": int(end.timestamp())}
    assert (await db_session.get(DecisionUsageModel, expired)).status == "released"
    current, previous = await repo.list_usage_history(TEST_ORG_ID)
    assert (current.period_start, current.period_end) == stub_stripe_subscription
    assert not current.billed and sum(current.counts.values()) == 0
    assert previous.period_end == current.period_start and previous.billed
    assert previous.stripe_invoice_id == invoice["id"] and previous.miner_events == 2
    assert previous.counts == previous.reported_counts and sum(previous.counts.values()) == 101_000


async def test_late_payment_preserves_the_next_periods_published_usage(
    db_session, paid_subscription, stub_stripe_subscription, deliver, redis_client, fake_stripe
):
    """The next month's published scan and live counters belong to the next invoice."""
    start, end = paid_subscription
    repo = BillingRepository(db_session)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID))
    await db_session.commit()
    subscription = webhook_helpers._subscription_updated(*stub_stripe_subscription)
    assert (await deliver(_event("customer.subscription.updated", subscription))).status_code == 200
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    ledger = DecisionLedger(db_session)
    scan, lease = await _reserve(ledger, sub, "session")
    assert await ledger.settle(TEST_PROJECT_ID, sub, scan, lease, sub.current_period_end - timedelta(seconds=1))
    await db_session.commit()
    service = UsageService(redis_client, db_session)
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 101_000})
    await service.check_and_increment(TEST_ORG_ID, "traces", 102_000, project_id=TEST_PROJECT_ID)
    await service.sync_to_database(TEST_ORG_ID)
    await db_session.commit()

    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    for report_id in await BillingReportRepository(db_session).pending_ids():
        assert await BillingReportingService(db_session).deliver(report_id)
    assert [charge["amount"] for charge in fake_stripe.calls] == [400]
    current, previous = await repo.list_usage_history(TEST_ORG_ID)
    assert previous.billed and previous.stripe_invoice_id == invoice["id"]
    assert previous.trace_count == 101_000 and previous.miner_events == 0
    assert current.period_start == end and not current.billed
    assert current.trace_count == 102_000 and current.miner_events == 1
    assert sum(current.reported_counts.values()) == 0
    remaining = await BillingService(db_session).calculate_unreported_overages(TEST_ORG_ID)
    assert remaining.overage_events == 2_001


async def test_paid_webhook_retries_until_last_reservation_expires(
    db_session, paid_subscription, stub_stripe_subscription, deliver, fake_stripe, monkeypatch
):
    """A temporarily blocked renewal can close on redelivery of the identical event."""
    start, end = paid_subscription
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID))
    await db_session.flush()
    scan, _ = await _reserve(DecisionLedger(db_session), sub, "session")
    await db_session.commit()
    invoice = _dahlia_invoice()
    body = _event("invoice.paid", invoice)
    clock = MagicMock()
    monkeypatch.setattr(decision_usage_repo, "datetime", clock)
    clock.now.return_value = end - timedelta(seconds=1)
    assert (await deliver(body)).status_code == 409
    assert not (await repo.get_current_usage_record(TEST_ORG_ID, start)).billed
    assert not await _reports(db_session)
    clock.now.return_value = end
    assert (await deliver(body)).status_code == 200
    current, previous = await repo.list_usage_history(TEST_ORG_ID)
    assert previous.billed and previous.stripe_invoice_id == invoice["id"]
    assert not current.billed and previous.miner_events == 0
    assert (await db_session.get(DecisionUsageModel, scan)).status == "released"
    assert not fake_stripe.calls


async def test_paid_renewal_closes_with_trailing_usage_even_when_stripe_delivery_is_down(
    deliver, db_session, redis_client, paid_subscription, stub_stripe_subscription, fake_stripe, monkeypatch
):
    start, end = paid_subscription
    key = UsageService._usage_key(TEST_ORG_ID, start)
    await redis_client.hset(key, mapping={"traces": 101_000})
    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.created", invoice))).status_code == 200
    assert len(fake_stripe.accepted) == 1
    # 6,250 more units arrive after the draft capture: exactly $25 to carry over.
    await redis_client.hset(key, mapping={"traces": 107_250})
    monkeypatch.setattr(stripe.InvoiceItem, "create", MagicMock(side_effect=stripe.APIConnectionError("offline")))
    for _ in range(2):  # distinct event IDs cannot reserve the same remainder twice
        assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    repo = BillingRepository(db_session)
    old = await repo.get_current_usage_record(TEST_ORG_ID, start)
    new = await repo.get_current_usage_record(TEST_ORG_ID, stub_stripe_subscription[0])
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert old.billed and old.reported_trace_count == 101_000
    assert not new.billed and new.trace_count == 0
    assert sub.current_period_start == stub_stripe_subscription[0]
    pending = await BillingReportRepository(db_session).pending_ids()
    assert len(pending) == 1
    assert not await BillingReportingService(db_session).deliver_safely(pending[0])
    reports = await _reports(db_session)
    carryover = next(r for r in reports if r.status == "pending")
    assert carryover.requests["events"]["amount"] == 2500
    assert "invoice" not in carryover.requests["events"]
    assert carryover.requests["events"]["period"] == {"start": int(start.timestamp()), "end": int(end.timestamp())}
    monkeypatch.setattr(stripe.InvoiceItem, "create", fake_stripe.create)
    assert await BillingReportingService(db_session).deliver(pending[0])
    old = await repo.get_current_usage_record(TEST_ORG_ID, start)
    assert old.billed and old.reported_trace_count == 107_250
    assert len(fake_stripe.accepted) == 2


async def test_crash_after_stripe_acceptance_reuses_frozen_request(
    db_session, paid_subscription, fake_stripe, monkeypatch
):
    report = await _stage(db_session, paid_subscription)
    crashed = False

    def uncertain(**params):
        nonlocal crashed
        result = fake_stripe.create(**params)
        if not crashed:
            crashed = True
            raise stripe.APIConnectionError("response lost after Stripe accepted")
        return result

    monkeypatch.setattr(stripe.InvoiceItem, "create", uncertain)
    service = BillingReportingService(db_session)
    assert not await service.deliver_safely(report.id)
    assert await service.deliver(report.id)
    assert len(fake_stripe.accepted) == 1
    assert fake_stripe.calls[0] == fake_stripe.calls[1]


async def test_expired_idempotency_recovers_known_item_or_requires_review(db_session, paid_subscription, fake_stripe):
    report = await _stage(db_session, paid_subscription)
    attempted = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    await BillingReportRepository(db_session).update(report.id, attempted_at={"events": attempted})
    await db_session.commit()
    # The request may have reached Stripe; no match is not permission to charge again.
    service = BillingReportingService(db_session)
    assert not await service.deliver(report.id)
    assert (await _reports(db_session))[0].status == "needs_review"
    assert not fake_stripe.calls
    # Once matching evidence exists, a reviewed retry can recover it without creation.
    fake_stripe.create(**report.requests["events"])
    await BillingReportRepository(db_session).update(report.id, status="pending")
    await db_session.commit()
    assert await service.deliver(report.id)
    assert len(fake_stripe.calls) == 1


async def test_usage_growth_during_failure_reserves_only_the_additional_delta(
    db_session, paid_subscription, fake_stripe
):
    first = await _stage(db_session, paid_subscription, count=101_000)
    # A rollback in one category and new usage in another still total 101,000.
    assert await _stage(db_session, paid_subscription, count=100_000, trace_evals=1_000) is None
    mix = {"count": 100_000, "trace_evals": 2_000, "session_evals": 1_000}
    second = await _stage(db_session, paid_subscription, **mix)
    assert first.requests["events"]["amount"] == 400
    assert second.requests["events"]["amount"] == 800
    assert await _stage(db_session, paid_subscription, **mix) is None
    # Confirmation order must come from the stored usage, even without a Stripe metadata count.
    requests = deepcopy(second.requests)
    del requests["events"]["metadata"]["to_count"]
    await BillingReportRepository(db_session).update(second.id, requests=requests)
    await db_session.commit()
    # Deliver out of order: the older unresolved obligation must not be hidden.
    service = BillingReportingService(db_session)
    assert await service.deliver(second.id)
    repo = BillingRepository(db_session)
    assert (await repo.get_current_usage_record(TEST_ORG_ID, paid_subscription[0])).reported_trace_count == 0
    assert await service.deliver(first.id)
    usage = await repo.get_current_usage_record(TEST_ORG_ID, paid_subscription[0])
    assert (
        usage.reported_counts
        == second.snapshot_counts
        == {
            "traces": 100_000,
            "trace_evals": 2_000,
            "session_evals": 1_000,
            "decision_trace_evals": 0,
            "decision_session_evals": 0,
        }
    )
    assert sum(item.amount for _, item in fake_stripe.accepted.values()) == 1_200


async def test_five_single_event_increments_cost_two_cents(db_session, paid_subscription, fake_stripe):
    service = BillingReportingService(db_session)
    for extra in range(1, 6):
        report = await _stage(db_session, paid_subscription, count=100_000, session_evals=extra)
        if report:
            assert set(report.requests) == {"events"}
            assert await service.deliver(report.id)
    assert [call["amount"] for call in fake_stripe.calls] == [1, 1]


@pytest.mark.parametrize("first_sync", [False, True])
async def test_overlapping_syncs_bill_one_complete_redis_snapshot(
    db_session, redis_client, paid_subscription, first_sync
):
    start, end = paid_subscription
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    if first_sync:
        await db_session.execute(delete(UsageRecordModel).where(UsageRecordModel.org_id == TEST_ORG_ID))
    else:
        await repo.upsert_usage_counters(TEST_ORG_ID, start, end, trace_count=100_000)
    await db_session.commit()

    key = UsageService._usage_key(TEST_ORG_ID, start)
    await redis_client.hset(key, "traces", 101_000)
    await UsageService(redis_client, db_session).sync_to_database(TEST_ORG_ID)
    # The first writer has saved its snapshot but still holds the transaction open.
    await redis_client.hset(key, mapping={"traces": 100_000, "trace_evals": 1_000})
    async with async_session_factory() as second_session:
        second_pid = await second_session.scalar(select(func.pg_backend_pid()))
        async with asyncio.TaskGroup() as workers:
            workers.create_task(UsageService(redis_client, second_session).sync_to_database(TEST_ORG_ID))
            async with asyncio.timeout(10):
                while not await db_session.scalar(select(func.pg_blocking_pids(second_pid))):
                    await asyncio.sleep(0.01)
            # A waiting writer must sample Redis after its turn starts.
            await redis_client.hset(key, mapping={"trace_evals": 900, "session_evals": 100})
            await db_session.commit()
        await second_session.commit()

    expected = {
        "traces": 100_000,
        "trace_evals": 900,
        "session_evals": 100,
        "decision_trace_evals": 0,
        "decision_session_evals": 0,
    }
    usage = await repo.get_current_usage_record(TEST_ORG_ID, start)
    assert usage.counts == expected
    report = await BillingReportingService(db_session).stage(sub, start)
    assert report.snapshot_counts == expected
    assert report.requests["events"]["amount"] == 400


async def test_pooled_estimate_keeps_reserved_charges_after_rollback(
    db_session, redis_client, paid_subscription, fake_stripe
):
    start, _ = paid_subscription
    key = UsageService._usage_key(TEST_ORG_ID, start)
    reporting = BillingReportingService(db_session)

    async def check_overview(traces, *, reported, pending):
        await redis_client.hset(key, "traces", traces)
        overview = await get_billing_overview(TEST_ORG_ID, db_session, redis_client)
        assert overview.overage_events == max(0, traces - 100_000)
        assert Decimal(overview.reported_overage_cost) == reported
        assert Decimal(overview.pending_overage_cost) == pending
        assert Decimal(overview.total_overage_cost) == reported + pending
        assert overview.estimated_total_cents == 29_900 + 100 * (reported + pending)

    first = await _stage(db_session, paid_subscription, count=101_000)
    await check_overview(100_000, reported=0, pending=4)
    await check_overview(103_000, reported=0, pending=12)
    second = await _stage(db_session, paid_subscription, count=103_000)
    assert await reporting.deliver(second.id)
    await check_overview(100_000, reported=8, pending=4)
    assert await reporting.deliver(first.id)
    await check_overview(100_000, reported=12, pending=0)


async def test_draft_attempt_then_paid_webhook_does_not_duplicate_reserved_charge(
    deliver, db_session, paid_subscription, stub_stripe_subscription, fake_stripe, monkeypatch
):
    report = await _stage(db_session, paid_subscription, invoice="in_draft")

    def uncertain(**params):
        fake_stripe.create(**params)
        raise stripe.APIConnectionError("response lost")

    monkeypatch.setattr(stripe.InvoiceItem, "create", uncertain)
    assert not await BillingReportingService(db_session).deliver_safely(report.id)
    assert (await deliver(_event("invoice.paid", _dahlia_invoice(id="in_draft")))).status_code == 200
    assert len(await BillingReportRepository(db_session).pending_ids()) == 1
    monkeypatch.setattr(stripe.InvoiceItem, "create", fake_stripe.create)
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **kw: SimpleNamespace(status="paid"))
    assert await BillingReportingService(db_session).deliver(report.id)
    assert len(fake_stripe.accepted) == 1
    assert fake_stripe.calls[0] == fake_stripe.calls[1]


async def test_finalization_race_definitive_rejection_becomes_carryover(
    db_session, paid_subscription, fake_stripe, monkeypatch
):
    report = await _stage(db_session, paid_subscription, invoice="in_race")
    statuses = iter(["draft", "paid"])
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **kw: SimpleNamespace(status=next(statuses)))

    def create(**params):
        if "invoice" in params:
            raise stripe.InvalidRequestError(
                "Invoice is no longer editable", param="invoice", code="invoice_not_editable"
            )
        return fake_stripe.create(**params)

    monkeypatch.setattr(stripe.InvoiceItem, "create", create)
    assert await BillingReportingService(db_session).deliver(report.id)
    assert len(fake_stripe.accepted) == 1
    assert fake_stripe.calls[0]["idempotency_key"].endswith(":carryover")
    assert "invoice" not in fake_stripe.calls[0]


async def test_late_counters_after_closure_are_captured_without_reopening_or_rebilling_history(
    deliver, db_session, redis_client, paid_subscription, stub_stripe_subscription, fake_stripe
):
    start, end = paid_subscription
    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    marker = (await _reports(db_session))[0]
    assert marker.requests == {} and marker.status == "reported"
    marker_id = str(marker.id)
    await db_session.commit()
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 102_000})
    for _ in range(2):
        await _check_closed_billing_period(str(TEST_ORG_ID), start.isoformat(), end.isoformat(), marker_id)
    reports = await _reports(db_session)
    assert len(reports) == 2
    assert next(r for r in reports if r.requests).requests["events"]["amount"] == 800
    old = await BillingRepository(db_session).get_current_usage_record(TEST_ORG_ID, start)
    assert old.billed and old.trace_count == 102_000
    assert not fake_stripe.calls


async def test_canceled_subscription_holds_carryover_for_review_not_another_subscription(
    db_session, paid_subscription, fake_stripe
):
    report = await _stage(db_session, paid_subscription)
    await BillingRepository(db_session).update_subscription(TEST_ORG_ID, stripe_subscription_id="sub_replacement")
    await db_session.commit()
    assert not await BillingReportingService(db_session).deliver(report.id)
    assert (await _reports(db_session))[0].status == "needs_review"
    assert not fake_stripe.calls


async def test_reservation_and_period_close_roll_back_together(db_session, paid_subscription):
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(TEST_ORG_ID, *paid_subscription, trace_count=101_000)
    await db_session.commit()
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    await BillingReportingService(db_session).stage(sub, paid_subscription[0], closing_invoice_id="in_atomic")
    await repo.mark_billed(TEST_ORG_ID, paid_subscription[0], "in_atomic")
    await db_session.rollback()
    assert not await _reports(db_session)
    assert not (await repo.get_current_usage_record(TEST_ORG_ID, paid_subscription[0])).billed


async def test_concurrent_reservations_do_not_overlap(db_session, paid_subscription):
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(TEST_ORG_ID, *paid_subscription, trace_count=101_000)
    await db_session.commit()

    async def stage():
        async with async_session_factory() as session:
            sub = await BillingRepository(session).get_subscription_by_org(TEST_ORG_ID)
            report = await BillingReportingService(session).stage(sub, paid_subscription[0])
            await session.commit()
            return report

    reports = await asyncio.gather(stage(), stage())
    assert sum(r is not None for r in reports) == 1


async def test_locked_delivery_is_skipped_by_other_workers(db_session, paid_subscription, fake_stripe):
    report = await _stage(db_session, paid_subscription)
    await BillingReportRepository(db_session).lock_report(report.id)
    async with async_session_factory() as other:
        assert not await BillingReportingService(other).deliver(report.id)
    assert not fake_stripe.calls
    await db_session.rollback()
    assert await BillingReportingService(db_session).deliver(report.id)


async def test_reserved_period_keeps_original_pricing_after_plan_change(db_session, paid_subscription):
    first = await _stage(db_session, paid_subscription, count=101_000)
    await BillingRepository(db_session).update_subscription(TEST_ORG_ID, plan="ENTERPRISE")
    await db_session.commit()
    second = await _stage(db_session, paid_subscription, count=102_000)
    assert second.pricing == first.pricing
    assert second.requests["events"]["amount"] == 400


async def test_enterprise_renewal_honors_saved_category_pricing(
    db_session, paid_subscription, redis_client, deliver, fake_stripe, monkeypatch
):
    start, _ = paid_subscription
    with monkeypatch.context() as legacy:
        legacy.setattr(
            "app.services.billing_reporting_service.plan_pricing",
            lambda plan: {"unit_price": "0.004", "traces": 0, "trace_evals": 0, "session_evals": 0},
        )
        first = await _stage(db_session, paid_subscription, count=1_000)
    await BillingRepository(db_session).update_subscription(TEST_ORG_ID, plan="ENTERPRISE")
    await db_session.commit()
    assert (await BillingService(db_session).calculate_unreported_overages(TEST_ORG_ID)).total_cost == 4

    await redis_client.hset(
        UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 1_000, "session_evals": 500}
    )
    response = await deliver(_event("invoice.created", _dahlia_invoice()))
    assert response.status_code == 200
    assert [(p["metadata"]["category"], p["amount"]) for p in fake_stripe.calls] == [("session_evals", 200)]
    assert await BillingReportingService(db_session).deliver(first.id)
    assert fake_stripe.calls[-1] == first.requests["traces"]
    assert fake_stripe.calls[-1]["amount"] == 400


async def test_dispatcher_recovers_intents_without_requiring_active_subscription(
    db_session, paid_subscription, monkeypatch
):
    from app.infrastructure.queue import tasks

    report = await _stage(db_session, paid_subscription)
    await BillingRepository(db_session).update_subscription(TEST_ORG_ID, status="CANCELED")
    await db_session.commit()
    delivery = MagicMock()
    followup = MagicMock()
    monkeypatch.setattr(tasks.deliver_billing_report, "delay", delivery)
    monkeypatch.setattr(tasks.check_closed_billing_period, "delay", followup)
    result = await _dispatch_billing_reports()
    assert result == {"dispatched": 1}
    delivery.assert_called_once_with(str(report.id))
    followup.assert_not_called()


async def test_legacy_history_is_not_automatically_enrolled(db_session, paid_subscription):
    repo = BillingRepository(db_session)
    await repo.mark_billed(TEST_ORG_ID, paid_subscription[0], "in_historical")
    await db_session.commit()
    outbox = BillingReportRepository(db_session)
    assert await outbox.recent_closures(datetime.now(timezone.utc) - timedelta(days=7)) == []


async def test_late_usage_checks_are_bounded_but_delivery_obligations_do_not_expire(db_session, paid_subscription):
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(TEST_ORG_ID, *paid_subscription, trace_count=101_000)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    report = await BillingReportingService(db_session).stage(sub, paid_subscription[0], closing_invoice_id="in_old")
    await BillingReportRepository(db_session).update(
        report.id, created_at=datetime.now(timezone.utc) - timedelta(days=8)
    )
    await db_session.commit()
    outbox = BillingReportRepository(db_session)
    assert await outbox.recent_closures(datetime.now(timezone.utc) - timedelta(days=7)) == []
    assert await outbox.pending_ids() == [report.id]


async def test_expired_recovery_scan_is_bounded(db_session, paid_subscription, fake_stripe, monkeypatch):
    report = await _stage(db_session, paid_subscription)
    await BillingReportRepository(db_session).update(
        report.id, attempted_at={"events": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()}
    )
    await db_session.commit()
    scanned = 0

    def items():
        nonlocal scanned
        for _ in range(2000):
            scanned += 1
            yield SimpleNamespace(metadata={})

    monkeypatch.setattr(stripe.InvoiceItem, "list", lambda **kw: SimpleNamespace(auto_paging_iter=items))
    assert not await BillingReportingService(db_session).deliver(report.id)
    assert scanned == 1000
    assert (await _reports(db_session))[0].status == "needs_review"
    assert not fake_stripe.calls


@pytest.mark.parametrize("invoice", [None, "in_draft"])
async def test_reserved_request_uses_supported_stripe_create_parameters(db_session, paid_subscription, invoice):
    from stripe.params import InvoiceItemCreateParams

    report = await _stage(db_session, paid_subscription, invoice=invoice)
    params = report.requests["events"]
    # idempotency_key is an SDK request option, not a form-body parameter.
    assert set(params) - {"idempotency_key"} <= InvoiceItemCreateParams.__annotations__.keys()
    assert params["subscription"] == report.stripe_subscription_id
    assert params.get("invoice") == invoice


async def test_core_update_advances_report_timestamp(db_session, paid_subscription):
    report = await _stage(db_session, paid_subscription)
    repo = BillingReportRepository(db_session)
    old = datetime.now(timezone.utc) - timedelta(days=1)
    await repo.update(report.id, updated_at=old)
    await db_session.commit()

    before = datetime.now(timezone.utc)
    await repo.update(report.id, last_error="temporary Stripe failure")
    await db_session.commit()
    stored = (await _reports(db_session))[0]
    assert stored.updated_at >= before
    assert stored.updated_at > old


async def test_failed_batch_yields_to_newer_pending_reports(db_session, paid_subscription, monkeypatch):
    """The first 200 failures must not monopolize the next dispatch batch."""
    from uuid import uuid4

    first = await _stage(db_session, paid_subscription)
    repo = BillingReportRepository(db_session)
    old = datetime.now(timezone.utc) - timedelta(days=1)
    await repo.update(first.id, updated_at=old)
    for index in range(200):
        await repo.create(
            id=uuid4(),
            usage_record_id=first.usage_record_id,
            stripe_customer_id=first.stripe_customer_id,
            stripe_subscription_id=first.stripe_subscription_id,
            snapshot_trace_count=first.snapshot_trace_count,
            snapshot_trace_eval_count=first.snapshot_trace_eval_count,
            snapshot_session_eval_count=first.snapshot_session_eval_count,
            pricing=first.pricing,
            requests=first.requests,
            updated_at=old + timedelta(seconds=index + 1),
        )
    await db_session.commit()
    original = await repo.pending_ids()
    all_ids = await repo.pending_ids(limit=201)
    assert len(original) == 200
    waiting = all_ids[-1]
    assert waiting not in original

    # Fail before the first create attempt, exercising deliver_safely's Core
    # error update rather than relying on another update to refresh the clock.
    async def fail_delivery(self, report_id):
        raise RuntimeError("Stripe unavailable")

    monkeypatch.setattr(BillingReportingService, "deliver", fail_delivery)
    service = BillingReportingService(db_session)
    for report_id in original:
        assert not await service.deliver_safely(report_id)
    assert (await repo.pending_ids())[0] == waiting

"""End-to-end tests for the Stripe webhook route against a real database.

These drive the full path a Stripe delivery actually takes — HTTP POST, signature
verification, event dispatch, handler, DB commit — and then assert the rows
changed.  The unit tests in ``tests/unit/test_stripe_api_contract.py`` cover the
field accessors in isolation; these prove the wiring works for real.

The payloads are shaped like the pinned API version (``2026-03-25.dahlia``),
where an invoice carries its subscription at
``parent.subscription_details.subscription`` rather than at the top level.
Reading the old path returned ``None``, so every ``invoice.paid`` exited early and
no billing period was ever marked billed.
"""

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from itertools import permutations
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import redis.asyncio as aioredis
import stripe
from httpx import AsyncClient, Response
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models import SubscriptionModel, UsageRecordModel
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.redis.client import redis_pool
from app.infrastructure.redis.locks import acquire_owned_lock
from app.registry.constants import SubscriptionPlan, SubscriptionStatus
from app.registry.settings import settings
from app.services.billing_service import BillingService
from app.services.usage_service import UsageService
from app.services.billing_reporting_service import BillingReportingService
from app.infrastructure.db.repositories.billing_report_repo import BillingReportRepository

from .conftest import TEST_ORG_ID

_WEBHOOK_PATH = "/webhooks/stripe"
_STRIPE_SUB_ID = "sub_webhook_verify"


@pytest.fixture
async def redis_client():
    """Use the same isolated Redis database as webhook handlers."""
    async with aioredis.Redis(connection_pool=redis_pool) as client:
        yield client


@pytest.fixture(autouse=True)
async def _drop_pooled_redis_connections():
    """Release the module-level Redis pool between tests.

    Unlike the rest of the API, the webhook route takes its Redis client from the
    module-level ``redis_pool`` rather than the ``get_redis`` dependency, so the
    autouse override in ``conftest`` does not reach it.  Each test gets a fresh
    event loop, and connections pooled on a previous one raise "Event loop is
    closed" when reused — the same hazard the engine ``dispose()`` in conftest
    guards against.
    """
    yield
    await redis_pool.disconnect()


def _sign(payload: bytes) -> str:
    """Build a valid ``Stripe-Signature`` header for *payload*."""
    timestamp = int(time.time())
    signed = f"{timestamp}.{payload.decode()}".encode()
    digest = hmac.new(settings.STRIPE_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _event(event_type: str, invoice: dict) -> bytes:
    """Serialise a Stripe event envelope around *invoice*."""
    return json.dumps(
        {
            "id": f"evt_{uuid4().hex}",
            "object": "event",
            "api_version": "2026-03-25.dahlia",
            "type": event_type,
            "data": {"object": invoice},
        }
    ).encode()


def _dahlia_invoice(**overrides) -> dict:
    """An invoice as the pinned API version renders it — no top-level subscription.

    Defaults to a *renewal* (``subscription_cycle``), the only billing reason that
    closes the period it was billed for.
    """
    invoice = {
        "id": f"in_{uuid4().hex[:16]}",
        "object": "invoice",
        "customer": "cus_webhook_verify",
        "status": "paid",
        "amount_paid": 0,
        "billing_reason": "subscription_cycle",
        "period_start": int(datetime(2026, 7, 28, tzinfo=timezone.utc).timestamp()),
        "period_end": int(datetime(2026, 8, 28, tzinfo=timezone.utc).timestamp()),
        "parent": {
            "quote_details": None,
            "subscription_details": {"metadata": {}, "subscription": _STRIPE_SUB_ID},
            "type": "subscription_details",
        },
    }
    invoice.update(overrides)
    return invoice


@pytest.fixture
def deliver(client: AsyncClient, db_session: AsyncSession):
    """Deliver a signed event, then drop the test session's cached ORM state.

    The route commits through its own ``async_session_factory()`` session, so
    ``db_session`` never observes those writes on its own: its identity map still
    holds the instances the fixtures inserted, and the factory sets
    ``expire_on_commit=False``, so a later ``select()`` hands back those same
    objects carrying their pre-webhook values.  The staleness is selective --
    columns the fixtures set explicitly (``billed``, the period bounds, ``status``)
    read stale, while ones they left unset are populated by the query -- which is
    how an assertion on ``billed`` can fail with the ``stripe_invoice_id`` check
    beside it still passing.  Expiring here forces the next read to hit the
    database.
    """

    async def _deliver(body: bytes, *, signature: str | None = None) -> Response:
        response = await client.post(
            _WEBHOOK_PATH,
            content=body,
            headers={
                "Stripe-Signature": signature or _sign(body),
                "Content-Type": "application/json",
            },
        )
        db_session.expire_all()
        return response

    return _deliver


@pytest.fixture
async def paid_subscription(db_session: AsyncSession) -> tuple[datetime, datetime]:
    """A STARTUP subscription with an unbilled usage record for the current period.

    Counters stay at zero so overage reporting short-circuits before reaching
    Stripe — these tests must not need network access.
    """
    await db_session.execute(delete(UsageRecordModel).where(UsageRecordModel.org_id == TEST_ORG_ID))
    await db_session.execute(delete(SubscriptionModel).where(SubscriptionModel.org_id == TEST_ORG_ID))
    await db_session.commit()

    period_start = datetime(2026, 7, 28, tzinfo=timezone.utc)
    period_end = datetime(2026, 8, 28, tzinfo=timezone.utc)

    repo = BillingRepository(db_session)
    await repo.create_subscription(
        TEST_ORG_ID,
        plan=SubscriptionPlan.STARTUP,
        stripe_customer_id="cus_webhook_verify",
        stripe_subscription_id=_STRIPE_SUB_ID,
        period_start=period_start,
        period_end=period_end,
    )
    await repo.get_or_create_usage_record(TEST_ORG_ID, period_start, period_end)
    await db_session.commit()
    return period_start, period_end


@pytest.fixture
def stub_stripe_subscription(monkeypatch: pytest.MonkeyPatch) -> tuple[datetime, datetime]:
    """Stub ``Subscription.retrieve`` — the only outbound call on this path."""
    new_start = datetime(2026, 8, 28, tzinfo=timezone.utc)
    new_end = datetime(2026, 9, 28, tzinfo=timezone.utc)
    _stub_period(monkeypatch, new_start, new_end)
    return new_start, new_end


def _stub_period(monkeypatch, start: datetime, end: datetime) -> None:
    item = MagicMock(
        current_period_start=int(start.timestamp()),
        current_period_end=int(end.timestamp()),
    )
    monkeypatch.setattr(
        stripe.Subscription,
        "retrieve",
        lambda *args, **kwargs: MagicMock(status="active", items=MagicMock(data=[item])),
    )


async def test_invoice_paid_marks_the_period_billed(
    deliver,
    db_session: AsyncSession,
    paid_subscription: tuple[datetime, datetime],
    stub_stripe_subscription: tuple[datetime, datetime],
) -> None:
    """The bug this fixes: history showed 'pending' because this never ran."""
    period_start, _ = paid_subscription
    new_start, new_end = stub_stripe_subscription
    invoice = _dahlia_invoice()

    response = await deliver(_event("invoice.paid", invoice))
    assert response.status_code == 200

    repo = BillingRepository(db_session)
    record = await repo.get_current_usage_record(TEST_ORG_ID, period_start)
    assert record is not None
    assert record.billed is True, "invoice.paid must mark the closing period billed"
    assert record.stripe_invoice_id == invoice["id"], "the Stripe invoice must be linked"

    # ...and the subscription rolled onto the next period.
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert sub is not None
    assert sub.current_period_start == new_start
    assert sub.current_period_end == new_end
    assert sub.status == SubscriptionStatus.ACTIVE


async def test_signup_invoice_keeps_the_period_billable(
    deliver,
    db_session: AsyncSession,
    paid_subscription: tuple[datetime, datetime],
    stub_stripe_subscription: tuple[datetime, datetime],
) -> None:
    """A signup invoice must leave the period it opened billable.

    ``calculate_unreported_overages`` short-circuits on ``billed``, so closing the
    period here would forfeit every overage unit the customer accrues that month.
    """
    period_start, _ = paid_subscription

    response = await deliver(_event("invoice.paid", _dahlia_invoice(billing_reason="subscription_create")))
    assert response.status_code == 200

    record = await BillingRepository(db_session).get_current_usage_record(TEST_ORG_ID, period_start)
    assert record is not None
    assert record.billed is False, "signup must not close the period it opened"
    assert record.stripe_invoice_id is None


async def test_invoice_payment_failed_marks_past_due(
    deliver,
    db_session: AsyncSession,
    paid_subscription: tuple[datetime, datetime],
) -> None:
    """Dunning visibility: the status must reflect a failed payment."""
    response = await deliver(_event("invoice.payment_failed", _dahlia_invoice(status="open")))
    assert response.status_code == 200

    sub = await BillingRepository(db_session).get_subscription_by_org(TEST_ORG_ID)
    assert sub is not None
    assert sub.status == SubscriptionStatus.PAST_DUE


async def test_lock_acquire_retry_still_processes_webhook(
    deliver,
    db_session: AsyncSession,
    paid_subscription: tuple[datetime, datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay after Redis accepted the lock must still report acquisition."""
    calls = 0

    async def replayed_acquire(client, key: str, token: str, *, ttl: int) -> bool:
        nonlocal calls
        calls += 1
        assert await acquire_owned_lock(client, key, token, ttl=ttl) is True
        return await acquire_owned_lock(client, key, token, ttl=ttl)

    monkeypatch.setattr("app.api.v1.routes.webhooks.acquire_owned_lock", replayed_acquire)

    response = await deliver(_event("invoice.payment_failed", _dahlia_invoice(status="open")))
    assert response.status_code == 200
    assert calls == 1

    sub = await BillingRepository(db_session).get_subscription_by_org(TEST_ORG_ID)
    assert sub is not None
    assert sub.status == SubscriptionStatus.PAST_DUE


async def test_one_off_invoice_is_ignored(
    deliver,
    db_session: AsyncSession,
    paid_subscription: tuple[datetime, datetime],
) -> None:
    """An invoice with no subscription must not be treated as a renewal."""
    period_start, _ = paid_subscription

    response = await deliver(_event("invoice.paid", _dahlia_invoice(parent=None)))
    assert response.status_code == 200

    record = await BillingRepository(db_session).get_current_usage_record(TEST_ORG_ID, period_start)
    assert record is not None
    assert record.billed is False, "a one-off invoice must not close a billing period"


async def test_invalid_signature_is_rejected(deliver) -> None:
    """Signature verification still guards the endpoint."""
    response = await deliver(_event("invoice.paid", _dahlia_invoice()), signature="t=1,v1=deadbeef")
    assert response.status_code == 400


async def test_duplicate_delivery_is_processed_once(
    deliver,
    db_session: AsyncSession,
    paid_subscription: tuple[datetime, datetime],
    stub_stripe_subscription: tuple[datetime, datetime],
) -> None:
    """Stripe retries deliveries; the idempotency key must absorb them.

    The same event id is sent twice, each freshly signed. The second delivery must
    be recognised as a duplicate rather than advancing the period again.
    """
    period_start, _ = paid_subscription
    body = _event("invoice.paid", _dahlia_invoice())

    first = await deliver(body)
    second = await deliver(body)
    assert first.status_code == 200
    assert second.status_code == 200

    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert sub is not None
    # Advanced exactly once — a second advance would push into October.
    assert sub.current_period_end == datetime(2026, 9, 28, tzinfo=timezone.utc)

    # The original period is still the one marked billed.
    assert (await repo.get_current_usage_record(TEST_ORG_ID, period_start)) is not None


def _subscription_updated(start: datetime, end: datetime) -> dict:
    return {
        "id": _STRIPE_SUB_ID,
        "object": "subscription",
        "status": "active",
        "items": {
            "data": [{"current_period_start": int(start.timestamp()), "current_period_end": int(end.timestamp())}]
        },
    }


def _live_subscription(monkeypatch, start: datetime, end: datetime, **changes) -> dict:
    """Use the same Stripe shape for the signed update and the independent SDK lookup."""
    payload = {**_subscription_updated(start, end), "cancel_at": None, "canceled_at": None, **changes}
    live = stripe.Subscription.construct_from(payload, None)
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda *args, **kwargs: live)
    return payload


async def test_custom_cancel_date_can_move_and_be_removed_without_resetting_usage(
    deliver, db_session, redis_client, paid_subscription, monkeypatch
):
    start, end = paid_subscription
    repo = BillingRepository(db_session)
    original = await repo.get_current_usage_record(TEST_ORG_ID, start)
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 100_005})
    first = start + timedelta(days=12)
    second = start + timedelta(days=18)
    for cutoff in (first, second, end):
        payload = _live_subscription(
            monkeypatch,
            start,
            cutoff,
            cancel_at=int(cutoff.timestamp()) if cutoff != end else None,
            canceled_at=int((start + timedelta(days=2)).timestamp()) if cutoff != end else None,
        )
        for _ in range(2):
            assert (await deliver(_event("customer.subscription.updated", payload))).status_code == 200
        sub = await repo.get_subscription_by_org(TEST_ORG_ID)
        assert (sub.current_period_start, sub.current_period_end) == (start, cutoff)
        assert (sub.canceled_at is None) == (cutoff == end)
        [usage] = await repo.list_usage_history(TEST_ORG_ID)
        assert usage.id == original.id and usage.period_end == cutoff and not usage.billed
        assert usage.trace_count == 100_005 and usage.stripe_invoice_id is None
        cached = await UsageService(redis_client, db_session).get_current_usage(TEST_ORG_ID)
        assert cached.period_end == cutoff and cached.total_events == 100_005
        assert not await BillingReportRepository(db_session).list_for_usage(usage.id)

    # The first cancellation can arrive again after the reversal.
    stale = {**_subscription_updated(start, first), "cancel_at": int(first.timestamp())}
    assert (await deliver(_event("customer.subscription.updated", stale))).status_code == 200
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).current_period_end == end


async def test_custom_cancel_proration_does_not_close_the_current_window(
    deliver, db_session, paid_subscription, monkeypatch
):
    start, _ = paid_subscription
    cutoff = start + timedelta(days=12)
    change = _live_subscription(monkeypatch, start, cutoff, cancel_at=int(cutoff.timestamp()))
    proration = _dahlia_invoice(
        billing_reason="subscription_update", period_end=int((start + timedelta(days=3)).timestamp())
    )
    assert (await deliver(_event("invoice.created", {**proration, "status": "draft"}))).status_code == 200
    assert (await deliver(_event("invoice.paid", proration))).status_code == 200
    assert (await deliver(_event("customer.subscription.updated", change))).status_code == 200
    [current] = await BillingRepository(db_session).list_usage_history(TEST_ORG_ID)
    assert current.period_start == start and current.period_end == cutoff
    assert not current.billed and current.stripe_invoice_id is None
    assert not await BillingReportRepository(db_session).list_for_usage(current.id)


def _checkout() -> dict:
    return {
        "id": "cs_previous_signup",
        "object": "checkout.session",
        "metadata": {"org_id": str(TEST_ORG_ID), "plan": "STARTUP"},
        "customer": "cus_webhook_verify",
        "subscription": _STRIPE_SUB_ID,
    }


async def test_first_checkout_opens_only_one_paid_window(deliver, db_session, paid_subscription, monkeypatch):
    _, start = paid_subscription
    end = start + timedelta(days=31)
    repo = BillingRepository(db_session)
    await repo.update_subscription(TEST_ORG_ID, plan=SubscriptionPlan.HOBBY.value, stripe_subscription_id=None)
    await db_session.commit()
    _live_subscription(monkeypatch, start, end)
    for _ in range(2):
        assert (await deliver(_event("checkout.session.completed", _checkout()))).status_code == 200
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert sub.plan == SubscriptionPlan.STARTUP and sub.stripe_subscription_id == _STRIPE_SUB_ID
    current, previous = await repo.list_usage_history(TEST_ORG_ID)
    assert previous.period_end == current.period_start == start
    assert not current.billed and current.period_end == end


async def test_replayed_checkout_cannot_bypass_a_cycle_reset(deliver, db_session, paid_subscription, monkeypatch):
    start, end = paid_subscription
    cutoff = start + timedelta(days=14)
    change = _live_subscription(
        monkeypatch, cutoff, cutoff + timedelta(days=31), billing_cycle_anchor=int(cutoff.timestamp())
    )
    assert (await deliver(_event("checkout.session.completed", _checkout()))).status_code == 200
    repo = BillingRepository(db_session)
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).current_period_end == end
    assert (await deliver(_event("customer.subscription.updated", change))).status_code == 200
    current, old = await repo.list_usage_history(TEST_ORG_ID)
    assert current.period_start == old.period_end == cutoff and old.billed and not current.billed


async def test_cycle_reset_without_invoice_closes_only_the_truncated_period(
    deliver, db_session, redis_client, paid_subscription, monkeypatch
):
    start, _ = paid_subscription
    cutoff = start + timedelta(hours=2)
    new_end = cutoff + timedelta(days=31)
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 500})
    payload = _live_subscription(monkeypatch, cutoff, new_end, billing_cycle_anchor=int(cutoff.timestamp()))
    for _ in range(2):
        assert (await deliver(_event("customer.subscription.updated", payload))).status_code == 200
    repo = BillingRepository(db_session)
    current, old = await repo.list_usage_history(TEST_ORG_ID)
    assert (old.period_start, old.period_end, old.trace_count) == (start, cutoff, 500)
    assert old.billed and old.stripe_invoice_id is None
    assert (current.period_start, current.period_end) == (cutoff, new_end)
    assert not current.billed and current.trace_count == 0
    assert not await BillingReportRepository(db_session).pending_ids()
    usage = UsageService(redis_client, db_session)
    assert await usage.check_and_increment(TEST_ORG_ID, "traces", 9) == 9
    assert (await usage.get_period_counts(TEST_ORG_ID, start))["traces"] == 500
    assert (await usage.get_current_usage(TEST_ORG_ID)).total_events == 9


@pytest.mark.parametrize("closed_destination", [False, True])
async def test_cycle_reset_cannot_overlap_or_reopen_another_period(
    deliver, db_session, paid_subscription, monkeypatch, closed_destination
):
    start, end = paid_subscription
    cutoff = start + timedelta(days=14)
    next_end = cutoff + timedelta(days=31)
    existing = cutoff if closed_destination else end
    repo = BillingRepository(db_session)
    await repo.create_usage_record(TEST_ORG_ID, existing, next_end)
    if closed_destination:
        await repo.mark_billed(TEST_ORG_ID, existing, "in_already_paid")
    await db_session.commit()
    change = _live_subscription(monkeypatch, cutoff, next_end, billing_cycle_anchor=int(cutoff.timestamp()))
    assert (await deliver(_event("customer.subscription.updated", change))).status_code == 409
    other, original = await repo.list_usage_history(TEST_ORG_ID)
    assert other.period_start == existing and other.billed == closed_destination
    assert original.period_end == end and not original.billed
    assert not await BillingReportRepository(db_session).list_for_usage(original.id)
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).current_period_start == start


async def test_enterprise_cycle_reset_links_paid_invoice_without_usage_charges(
    deliver, db_session, redis_client, paid_subscription, monkeypatch
):
    start, _ = paid_subscription
    cutoff = start + timedelta(days=14)
    repo = BillingRepository(db_session)
    await repo.update_subscription(TEST_ORG_ID, plan=SubscriptionPlan.ENTERPRISE.value)
    await db_session.commit()
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 1_000_000})
    change = _live_subscription(
        monkeypatch, cutoff, cutoff + timedelta(days=31), billing_cycle_anchor=int(cutoff.timestamp())
    )
    invoice = _dahlia_invoice(billing_reason="subscription_update", period_end=int(cutoff.timestamp()))
    assert (await deliver(_event("customer.subscription.updated", change))).status_code == 200
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    current, old = await repo.list_usage_history(TEST_ORG_ID)
    assert old.billed and old.stripe_invoice_id == invoice["id"] and old.trace_count == 1_000_000
    assert not current.billed and not await BillingReportRepository(db_session).pending_ids()


@pytest.mark.parametrize("deleted_first", [True, False])
@pytest.mark.parametrize("rescheduled", [True, False])
async def test_custom_cancellation_ends_at_actual_stripe_cutoff(
    deliver, db_session, redis_client, paid_subscription, monkeypatch, deleted_first, rescheduled
):
    start, _ = paid_subscription
    if rescheduled:
        earlier = start + timedelta(days=5)
        initial = _live_subscription(monkeypatch, start, earlier, cancel_at=int(earlier.timestamp()))
        assert (await deliver(_event("customer.subscription.updated", initial))).status_code == 200
    cutoff = start + timedelta(days=10)
    timestamp = int(cutoff.timestamp())
    change = _live_subscription(monkeypatch, start, cutoff, cancel_at=timestamp)
    ended = {**change, "status": "canceled", "ended_at": timestamp}
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 101_000})
    create = MagicMock(return_value=MagicMock(id="ii_termination"))
    monkeypatch.setattr(stripe.InvoiceItem, "create", create)
    events = [("customer.subscription.deleted", ended), ("customer.subscription.updated", change)]
    if not deleted_first:
        events.reverse()
    for name, payload in events * 2:
        assert (await deliver(_event(name, payload))).status_code == 200
    _live_subscription(monkeypatch, start, cutoff, status="canceled", ended_at=timestamp)
    assert (await deliver(_event("checkout.session.completed", _checkout()))).status_code == 200
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    current, old = await repo.list_usage_history(TEST_ORG_ID)
    assert sub.plan == SubscriptionPlan.HOBBY and sub.current_period_start == current.period_start
    assert old.billed and old.period_end == cutoff and old.trace_count == 101_000
    assert not current.billed and not current.trace_count
    assert create.call_count == 1 and create.call_args.kwargs["amount"] == 400
    assert create.call_args.kwargs["period"]["end"] == timestamp


@pytest.mark.parametrize("case", ["unconfirmed_anchor", "unconfirmed_cancellation", "closed", "busy"])
async def test_cycle_reset_requires_proof_and_an_open_period(
    deliver, db_session, redis_client, paid_subscription, monkeypatch, case
):
    from app.registry.constants import OVERAGE_LOCK_PREFIX

    start, end = paid_subscription
    repo = BillingRepository(db_session)
    cutoff = start + timedelta(days=14)
    payload = _live_subscription(
        monkeypatch, cutoff, cutoff + timedelta(days=31), billing_cycle_anchor=int(cutoff.timestamp())
    )
    if case == "unconfirmed_anchor":
        _live_subscription(
            monkeypatch, cutoff, cutoff + timedelta(days=31), billing_cycle_anchor=int(start.timestamp())
        )
    elif case == "unconfirmed_cancellation":
        payload = _live_subscription(monkeypatch, start, cutoff)
        payload["cancel_at"] = int(cutoff.timestamp())
    elif case == "closed":
        await repo.mark_billed(TEST_ORG_ID, start, "in_untouchable")
        await db_session.commit()
    elif case == "busy":
        await redis_client.set(f"{OVERAGE_LOCK_PREFIX}{TEST_ORG_ID}", "another-worker", ex=60)
    body = _event("customer.subscription.updated", payload)
    assert (await deliver(body)).status_code == (500 if case == "busy" else 409)
    [original] = await repo.list_usage_history(TEST_ORG_ID)
    assert (original.period_start, original.period_end) == (start, end)
    assert original.stripe_invoice_id == ("in_untouchable" if case == "closed" else None)
    assert not await BillingReportRepository(db_session).list_for_usage(original.id)
    if case == "busy":
        await redis_client.delete(f"{OVERAGE_LOCK_PREFIX}{TEST_ORG_ID}")
        assert (await deliver(body)).status_code == 200


@pytest.mark.parametrize(
    "order", list(permutations(["invoice.created", "invoice.paid", "customer.subscription.updated"]))
)
async def test_renewal_event_order_never_closes_new_month(
    deliver, db_session, paid_subscription, stub_stripe_subscription, order
):
    old_start, _ = paid_subscription
    new_start, new_end = stub_stripe_subscription
    repo = BillingRepository(db_session)
    # The five-minute sync may already have created the next month's row.
    await repo.get_or_create_usage_record(TEST_ORG_ID, new_start, new_end)
    await db_session.commit()
    invoice = _dahlia_invoice()
    for event_type in order:
        obj = _subscription_updated(new_start, new_end) if event_type.startswith("customer.") else invoice
        assert (await deliver(_event(event_type, obj))).status_code == 200
    old = await repo.get_current_usage_record(TEST_ORG_ID, old_start)
    new = await repo.get_current_usage_record(TEST_ORG_ID, new_start)
    assert old.billed and old.stripe_invoice_id == invoice["id"]
    assert not new.billed and new.stripe_invoice_id is None


async def test_renewal_reports_old_redis_counters_to_exact_draft_once(
    deliver, db_session, redis_client, paid_subscription, stub_stripe_subscription, monkeypatch
):
    old_start, _ = paid_subscription
    new_start, new_end = stub_stripe_subscription
    assert (
        await deliver(_event("customer.subscription.updated", _subscription_updated(new_start, new_end)))
    ).status_code == 200
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, old_start), mapping={"traces": 101_000})
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, new_start), mapping={"traces": 104_000})
    create_item = MagicMock(return_value=MagicMock(id="ii_draft"))
    monkeypatch.setattr(stripe.InvoiceItem, "create", create_item)
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **k: MagicMock(status="draft"))
    invoice = _dahlia_invoice(status="draft")
    for _ in range(2):  # distinct event IDs, not just the route's duplicate filter
        assert (await deliver(_event("invoice.created", invoice))).status_code == 200
    assert create_item.call_count == 1
    assert create_item.call_args.kwargs["invoice"] == invoice["id"]
    assert create_item.call_args.kwargs["amount"] == 400
    assert create_item.call_args.kwargs["period"]["start"] == int(old_start.timestamp())
    assert (await deliver(_event("invoice.paid", {**invoice, "status": "paid"}))).status_code == 200
    repo = BillingRepository(db_session)
    old = await repo.get_current_usage_record(TEST_ORG_ID, old_start)
    assert old.trace_count == old.reported_trace_count == 101_000
    assert old.billed and old.stripe_invoice_id == invoice["id"]
    # New-period reporting must remain enabled after closing the previous month.
    await UsageService(redis_client, db_session).sync_to_database(TEST_ORG_ID)
    remaining = await BillingService(db_session).calculate_unreported_overages(TEST_ORG_ID)
    assert remaining.overage_events == 4000


@pytest.mark.parametrize("event_type", ["invoice.created", "invoice.paid"])
async def test_late_invoice_saves_carryover_instead_of_failing(
    deliver, db_session, paid_subscription, stub_stripe_subscription, monkeypatch, event_type
):
    old_start, old_end = paid_subscription
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(TEST_ORG_ID, old_start, old_end, trace_count=101_000)
    await db_session.commit()
    create_item = MagicMock(return_value=MagicMock(id="ii_carryover"))
    monkeypatch.setattr(stripe.InvoiceItem, "create", create_item)
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **k: MagicMock(status="paid"))
    # Even an old invoice.created payload still claiming draft must check live state.
    response = await deliver(_event(event_type, _dahlia_invoice(status="draft")))
    assert response.status_code == 200
    old = await repo.get_current_usage_record(TEST_ORG_ID, old_start)
    assert old.billed is (event_type == "invoice.paid")
    for report_id in await BillingReportRepository(db_session).pending_ids():
        assert await BillingReportingService(db_session).deliver(report_id)
    assert create_item.call_count == 1
    assert "invoice" not in create_item.call_args.kwargs
    assert create_item.call_args.kwargs["subscription"] == _STRIPE_SUB_ID
    old = await repo.get_current_usage_record(TEST_ORG_ID, old_start)
    assert old.reported_trace_count == 101_000


@pytest.mark.parametrize("event_type", ["invoice.created", "invoice.paid"])
async def test_busy_overage_lock_allows_same_event_retry(
    deliver, db_session, redis_client, paid_subscription, stub_stripe_subscription, event_type
):
    from app.registry.constants import OVERAGE_LOCK_PREFIX

    key = f"{OVERAGE_LOCK_PREFIX}{TEST_ORG_ID}"
    await redis_client.set(key, "other-owner", ex=60)
    body = _event(event_type, _dahlia_invoice())
    assert (await deliver(body)).status_code == 500
    old = await BillingRepository(db_session).get_current_usage_record(TEST_ORG_ID, paid_subscription[0])
    assert not old.billed
    assert await redis_client.get(key) == "other-owner"
    await redis_client.delete(key)
    assert (await deliver(body)).status_code == 200


async def test_delayed_subscription_event_cannot_rewind_period(
    deliver, db_session, paid_subscription, stub_stripe_subscription
):
    new_start, new_end = stub_stripe_subscription
    for start, end in [stub_stripe_subscription, paid_subscription]:
        assert (
            await deliver(_event("customer.subscription.updated", _subscription_updated(start, end)))
        ).status_code == 200
    sub = await BillingRepository(db_session).get_subscription_by_org(TEST_ORG_ID)
    assert (sub.current_period_start, sub.current_period_end) == (new_start, new_end)


async def test_invoice_cannot_copy_a_different_same_day_period_from_redis(
    deliver, db_session, redis_client, paid_subscription, stub_stripe_subscription
):
    """A date-only Redis key cannot prove the start of a missing invoice window."""
    start, end = paid_subscription
    actual = start + timedelta(seconds=1)
    repo = BillingRepository(db_session)
    await db_session.execute(delete(UsageRecordModel).where(UsageRecordModel.org_id == TEST_ORG_ID))
    await repo.update_subscription(TEST_ORG_ID, current_period_start=actual)
    await repo.create_usage_record(TEST_ORG_ID, actual, end)
    await db_session.commit()
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, actual), mapping={"traces": 101_000})

    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.paid", invoice))).status_code >= 400
    rows = await repo.list_usage_history(TEST_ORG_ID)
    assert [r.period_start for r in rows] == [actual] and not rows[0].billed
    assert not await BillingReportRepository(db_session).pending_ids()

    corrected = {**invoice, "period_start": int(actual.timestamp())}
    assert (await deliver(_event("invoice.paid", corrected))).status_code == 200
    old = await repo.get_current_usage_record(TEST_ORG_ID, actual)
    assert old.billed and old.stripe_invoice_id == invoice["id"] and old.trace_count == 101_000
    assert len(await BillingReportRepository(db_session).pending_ids()) == 1


async def test_overlapping_subscription_update_does_not_move_the_period(
    deliver, db_session, paid_subscription, stub_stripe_subscription
):
    start, end = paid_subscription
    overlap = _subscription_updated(end - timedelta(seconds=1), stub_stripe_subscription[1])
    assert (await deliver(_event("customer.subscription.updated", overlap))).status_code >= 400
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert (sub.current_period_start, sub.current_period_end) == (start, end)
    assert len(await repo.list_usage_history(TEST_ORG_ID)) == 1

    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    rows = await repo.list_usage_history(TEST_ORG_ID)
    assert len(rows) == 2 and rows[1].period_end == rows[0].period_start == end
    assert rows[1].billed and not rows[0].billed


async def test_disputed_dates_cannot_keep_suspended_access_active(
    deliver, db_session, paid_subscription, stub_stripe_subscription
):
    from app.infrastructure.db.models import MinerPolicyModel
    from .conftest import TEST_PROJECT_ID

    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID, state="RUNNING"))
    await db_session.commit()
    start, end = paid_subscription
    invalid = _subscription_updated(end - timedelta(seconds=1), stub_stripe_subscription[1])
    event = _event("customer.subscription.updated", {**invalid, "status": "unpaid"})
    assert (await deliver(event)).status_code == 409
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert (sub.current_period_start, sub.current_period_end) == (start, end)
    assert sub.status == SubscriptionStatus.INCOMPLETE
    assert (await db_session.get(MinerPolicyModel, TEST_PROJECT_ID)).state == "PAUSED"
    assert len(await repo.list_usage_history(TEST_ORG_ID)) == 1


async def test_paid_renewal_retries_if_subscription_lookup_has_not_advanced(
    deliver, db_session, paid_subscription, stub_stripe_subscription, monkeypatch
):
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(TEST_ORG_ID, *paid_subscription, trace_count=101_000)
    await db_session.commit()
    invoice = _dahlia_invoice()
    body = _event("invoice.paid", invoice)
    _stub_period(monkeypatch, *paid_subscription)
    assert (await deliver(body)).status_code == 500
    assert not (await repo.get_current_usage_record(TEST_ORG_ID, paid_subscription[0])).billed
    assert not await BillingReportRepository(db_session).pending_ids()
    _stub_period(monkeypatch, *stub_stripe_subscription)
    assert (await deliver(body)).status_code == 200
    current, closed = await repo.list_usage_history(TEST_ORG_ID)
    assert not current.billed and current.period_start == closed.period_end
    assert closed.billed and closed.stripe_invoice_id == invoice["id"]
    assert len(await BillingReportRepository(db_session).pending_ids()) == 1


async def test_replayed_payment_with_stale_subscription_cannot_create_a_phantom_period(
    deliver, db_session, paid_subscription, stub_stripe_subscription, monkeypatch
):
    start, end = paid_subscription
    new_start, new_end = stub_stripe_subscription
    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    _stub_period(monkeypatch, start + timedelta(seconds=1), end)
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    records = await BillingRepository(db_session).list_usage_history(TEST_ORG_ID)
    assert [(r.period_start, r.period_end, r.billed) for r in records] == [
        (new_start, new_end, False),
        (start, end, True),
    ]


async def test_idle_month_closes_even_when_payments_arrive_in_reverse_order(
    deliver, db_session, paid_subscription, stub_stripe_subscription, monkeypatch
):
    """No ingestion, usage sync or early invoice creates the intermediate row."""
    second, third = stub_stripe_subscription
    fourth = third + timedelta(days=30)
    first_invoice = _dahlia_invoice()
    for bounds in ((second, third), (third, fourth)):
        update = _event("customer.subscription.updated", _subscription_updated(*bounds))
        assert (await deliver(update)).status_code == 200
    _stub_period(monkeypatch, third, fourth)
    second_invoice = _dahlia_invoice(period_start=int(second.timestamp()), period_end=int(third.timestamp()))
    for invoice in (second_invoice, first_invoice):
        assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    rows = await BillingRepository(db_session).list_usage_history(TEST_ORG_ID)
    assert [(r.period_start, r.billed, r.stripe_invoice_id) for r in rows] == [
        (third, False, None),
        (second, True, second_invoice["id"]),
        (paid_subscription[0], True, first_invoice["id"]),
    ]


async def test_payment_failure_after_success_does_not_reopen_dunning(
    deliver, db_session, paid_subscription, stub_stripe_subscription
):
    invoice = _dahlia_invoice()
    assert (await deliver(_event("invoice.paid", invoice))).status_code == 200
    failed = _event("invoice.payment_failed", {**invoice, "status": "open"})
    assert (await deliver(failed)).status_code == 200
    sub = await BillingRepository(db_session).get_subscription_by_org(TEST_ORG_ID)
    assert sub.status == SubscriptionStatus.ACTIVE


async def test_partial_stripe_failure_retries_same_invoice_and_idempotency_keys(
    deliver, db_session, paid_subscription, monkeypatch
):
    from app.registry.exceptions import PandaProbeError

    start, end = paid_subscription
    repo = BillingRepository(db_session)
    await repo.upsert_usage_counters(TEST_ORG_ID, start, end, trace_count=51000, trace_eval_count=51000)
    await db_session.commit()
    create_item = MagicMock(
        side_effect=[MagicMock(id="ii_first"), PandaProbeError("simulated Stripe failure"), MagicMock(id="ii_second")]
    )
    monkeypatch.setattr(stripe.InvoiceItem, "create", create_item)
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **k: MagicMock(status="draft"))
    invoice = _dahlia_invoice(status="draft")
    body = _event("invoice.created", invoice)
    # The original deployment staged two category items. Retry the persisted report on the new deployment.
    with monkeypatch.context() as legacy:
        legacy.setattr(
            "app.services.billing_reporting_service.plan_pricing",
            lambda plan: {"unit_price": "0.004", "traces": 50_000, "trace_evals": 50_000, "session_evals": 1_000},
        )
        assert (await deliver(body)).status_code == 200
    old = await repo.get_current_usage_record(TEST_ORG_ID, start)
    assert old.reported_trace_count == old.reported_trace_eval_count == 0
    assert not old.billed
    assert (await deliver(body)).status_code == 200
    for report_id in await BillingReportRepository(db_session).pending_ids():
        assert await BillingReportingService(db_session).deliver(report_id)
    calls = create_item.call_args_list
    assert len(calls) == 3 and calls[1] == calls[2]
    assert all(call.kwargs["invoice"] == invoice["id"] for call in calls)
    old = await repo.get_current_usage_record(TEST_ORG_ID, start)
    assert old.reported_trace_count == old.reported_trace_eval_count == 51000


@pytest.mark.parametrize("state", ["paused", "unpaid", "incomplete_expired", "future_state"])
async def test_suspended_subscription_loses_miner_even_after_delayed_webhooks(
    deliver,
    db_session,
    paid_subscription,
    stub_stripe_subscription,
    state,
    monkeypatch,
):
    """A webhook outside the grace path cannot grant access or resume a project."""
    from app.infrastructure.db.models import MinerPolicyModel
    from .conftest import TEST_PROJECT_ID

    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID, state="RUNNING"))
    await db_session.commit()
    repo = BillingRepository(db_session)
    incoming = {**_subscription_updated(*stub_stripe_subscription), "status": state}
    result = await deliver(_event("customer.subscription.updated", incoming))
    assert result.status_code == 200
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).status == SubscriptionStatus.INCOMPLETE
    miner = await db_session.get(MinerPolicyModel, TEST_PROJECT_ID, populate_existing=True)
    assert miner.state == "PAUSED" and miner.reason == "entitlement_revoked"
    old = _subscription_updated(*paid_subscription)
    assert (await deliver(_event("customer.subscription.updated", old))).status_code == 200
    assert (await deliver(_event("invoice.payment_failed", _dahlia_invoice(status="open")))).status_code == 200
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).status == SubscriptionStatus.INCOMPLETE
    current = stripe.Subscription.retrieve(_STRIPE_SUB_ID)
    current.status = state
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda *a, **kw: current)
    assert (await deliver(_event("invoice.paid", _dahlia_invoice()))).status_code == 200
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).status == SubscriptionStatus.INCOMPLETE
    restored = _subscription_updated(*stub_stripe_subscription)
    # Two same-period events can arrive out of order. An old active
    # snapshot is insufficient to undo the effective suspension.
    assert (await deliver(_event("customer.subscription.updated", restored))).status_code == 200
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).status == SubscriptionStatus.INCOMPLETE
    current.status = "active"
    assert (await deliver(_event("customer.subscription.updated", restored))).status_code == 200
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).status == SubscriptionStatus.ACTIVE
    assert (await db_session.get(MinerPolicyModel, TEST_PROJECT_ID, populate_existing=True)).state == "PAUSED"


async def test_cancellation_is_sealed_before_reporting_and_idempotent(
    deliver, db_session, redis_client, paid_subscription, monkeypatch
):
    """The last Miner event must appear once in the pooled report, even on webhook retry."""
    from app.infrastructure.db.engine import async_session_factory
    from app.infrastructure.db.models import MinerPolicyModel
    from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
    from app.registry.constants import OVERAGE_LOCK_PREFIX
    from .conftest import TEST_PROJECT_ID

    start, end = paid_subscription
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    db_session.add(MinerPolicyModel(project_id=TEST_PROJECT_ID, state="RUNNING"))
    await db_session.flush()
    ledger = DecisionLedger(db_session)
    scan, lease = uuid4().hex, uuid4()
    assert await ledger.reserve(
        project=TEST_PROJECT_ID,
        sub=sub,
        kind="trace",
        origin="live",
        scan_id=scan,
        lease=lease,
        expires=end,
        cap=1,
        now=start,
    )
    assert await ledger.settle(TEST_PROJECT_ID, sub, scan, lease, start)
    await db_session.commit()
    await redis_client.hset(UsageService._usage_key(TEST_ORG_ID, start), mapping={"traces": 100999})
    kind = "customer.subscription.deleted"
    event = {"id": _STRIPE_SUB_ID, "object": "subscription", "status": "canceled"}
    body = _event(kind, event)
    key = f"{OVERAGE_LOCK_PREFIX}{TEST_ORG_ID}"
    await redis_client.set(key, "other-owner", ex=60)
    assert (await deliver(body)).status_code == 500
    assert not (await repo.get_current_usage_record(TEST_ORG_ID, start)).billed
    assert await redis_client.get(key) == "other-owner"
    await redis_client.delete(key)
    create = MagicMock(return_value=MagicMock(id="ii_ending"))
    monkeypatch.setattr(stripe.InvoiceItem, "create", create)
    observed = []
    original = BillingReportingService.deliver_safely

    async def check_before_delivery(self, report_id):
        async with async_session_factory() as other:
            observed.append((await BillingRepository(other).get_current_usage_record(TEST_ORG_ID, start)).billed)
        return await original(self, report_id)

    monkeypatch.setattr(BillingReportingService, "deliver_safely", check_before_delivery)
    assert (await deliver(body)).status_code == 200
    assert (await deliver(_event(kind, event))).status_code == 200
    assert observed == [True]
    assert create.call_count == 1 and create.call_args.kwargs["amount"] == 400
    assert create.call_args.kwargs["subscription"] == _STRIPE_SUB_ID
    record = await repo.get_current_usage_record(TEST_ORG_ID, start)
    assert record.billed and record.decision_trace_eval_count == record.reported_decision_trace_eval_count == 1
    assert (await repo.get_subscription_by_org(TEST_ORG_ID)).plan == SubscriptionPlan.HOBBY
    assert (await db_session.get(MinerPolicyModel, TEST_PROJECT_ID, populate_existing=True)).state == "PAUSED"


@pytest.mark.parametrize("reason", ["subscription_create", "subscription_cycle"])
@pytest.mark.parametrize("replacement", [False, True])
async def test_subscription_change_during_invoice_lookup_does_not_restore_access(
    deliver, db_session, paid_subscription, stub_stripe_subscription, monkeypatch, reason, replacement
):
    """A paid receipt on its way in cannot undo a concurrent revocation or a new checkout."""
    from app.infrastructure.db.engine import async_session_factory

    original = BillingRepository.get_subscription_by_stripe_subscription
    changed = False
    owner = "sub_new_checkout" if replacement else _STRIPE_SUB_ID

    async def revoke_after_read(repo, subscription_id, *, lock=False):
        nonlocal changed
        first_read = await original(repo, subscription_id, lock=lock)
        if first_read and not lock and not changed:
            changed = True
            # Simulate another webhook winning the race while the invoice
            # handler resolves the live period outside the transaction fence.
            async with async_session_factory.begin() as other:
                await BillingRepository(other).update_subscription(
                    TEST_ORG_ID, stripe_subscription_id=owner, status=SubscriptionStatus.INCOMPLETE.value
                )
        return first_read

    monkeypatch.setattr(BillingRepository, "get_subscription_by_stripe_subscription", revoke_after_read)
    body = _event("invoice.paid", _dahlia_invoice(billing_reason=reason))
    result = await deliver(body)
    assert changed
    repo = BillingRepository(db_session)
    sub = await repo.get_subscription_by_org(TEST_ORG_ID)
    assert sub.stripe_subscription_id == owner and sub.status == SubscriptionStatus.INCOMPLETE
    assert (sub.current_period_start, sub.current_period_end) == paid_subscription
    assert not (await repo.get_current_usage_record(TEST_ORG_ID, paid_subscription[0])).billed
    assert await repo.get_current_usage_record(TEST_ORG_ID, stub_stripe_subscription[0]) is None
    if replacement:
        assert result.status_code == 200
    else:
        assert result.status_code == 500
        # A new lookup on the retry obtains the current subscription state.
        current = stripe.Subscription.retrieve(_STRIPE_SUB_ID)
        current.status = "incomplete"
        monkeypatch.setattr(stripe.Subscription, "retrieve", lambda *a, **kw: current)
        assert (await deliver(body)).status_code == 200
        renewed = await repo.get_subscription_by_org(TEST_ORG_ID)
        assert renewed.status == SubscriptionStatus.INCOMPLETE
        assert (renewed.current_period_start, renewed.current_period_end) == stub_stripe_subscription
        old = await repo.get_current_usage_record(TEST_ORG_ID, paid_subscription[0])
        assert old.billed is (reason == "subscription_cycle")

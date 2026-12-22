"""Contract tests for the pinned Stripe API version (no infra required).

``billing_service`` is written against one pinned API version, which must match
the version configured on the Stripe webhook endpoint.  Stripe moves fields
between generations, and a moved field reads back as ``None`` rather than
raising — so a mismatch shows up as a handler silently doing nothing.

That is not hypothetical: the Basil generation relocated
``Invoice.subscription`` to ``parent.subscription_details.subscription``, and the
invoice handlers kept reading the old path.  Every ``invoice.paid`` exited early,
so no billing period was ever marked billed and each period's trailing overage
went unbilled.

These tests pin two things:

1. every Stripe field the service reads still exists in the installed SDK, so a
   version or SDK bump fails here instead of in production;
2. the invoice handlers actually act on a payload shaped like the pinned
   version.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
import stripe

from app.core.billing.entities import OverageDetail, Subscription, UsageRecord
from app.registry.constants import SubscriptionPlan, SubscriptionStatus
from app.registry.exceptions import PandaProbeError
from app.services.billing_service import (
    STRIPE_API_VERSION,
    BillingService,
    _invoice_subscription_id,
    _invoice_period,
)

# ---------------------------------------------------------------------------
# Payload fixtures
#
# Copied from real objects fetched from the live account at
# ``2026-03-25.dahlia`` — note the absent top-level ``subscription``.
# ---------------------------------------------------------------------------

_SUB_ID = "sub_1TR44d383qTt3y6KDWXCEL2U"

#: A renewal invoice — the one kind that closes the period it was billed for.
_DAHLIA_INVOICE = {
    "id": "in_1Ty3SI383qTt3y6Kam9NvvmQ",
    "object": "invoice",
    "customer": "cus_TEST",
    "status": "paid",
    "amount_paid": 0,
    "billing_reason": "subscription_cycle",
    "period_start": int(datetime(2026, 7, 28, tzinfo=timezone.utc).timestamp()),
    "period_end": int(datetime(2026, 8, 28, tzinfo=timezone.utc).timestamp()),
    "parent": {
        "quote_details": None,
        "subscription_details": {"metadata": {}, "subscription": _SUB_ID},
        "type": "subscription_details",
    },
}

#: The invoice Stripe pays at signup. Observed on the live account with a
#: zero-length period, because it opens a billing period rather than closing one.
_SIGNUP_INVOICE = {**_DAHLIA_INVOICE, "id": "in_SIGNUP", "billing_reason": "subscription_create"}

#: Pre-Basil shape, retained because the accessor keeps a legacy fallback.
_LEGACY_INVOICE = {
    "id": "in_LEGACY",
    "object": "invoice",
    "customer": "cus_TEST",
    "subscription": _SUB_ID,
}

#: A one-off invoice — not tied to any subscription. Handlers must skip these.
_ONE_OFF_INVOICE = {
    "id": "in_ONEOFF",
    "object": "invoice",
    "customer": "cus_TEST",
    "parent": None,
}


def _invoice(payload: dict) -> stripe.Invoice:
    """Build a Stripe object the way ``Webhook.construct_event`` would."""
    return stripe.Invoice.construct_from(payload, "sk_test_dummy")


# ---------------------------------------------------------------------------
# 1. Field-level contract against the installed SDK
# ---------------------------------------------------------------------------


def test_pinned_version_is_a_dahlia_generation_version() -> None:
    """The accessors below assume Dahlia-era shapes; keep the pin in that family."""
    assert STRIPE_API_VERSION.endswith(".dahlia")


def test_invoice_item_create_accepts_subscription_scope() -> None:
    """Do not confuse removed response fields with supported create parameters."""
    from stripe.params import InvoiceItemCreateParams

    # The version-specific API reference also documents subscription scoping:
    # https://docs.stripe.com/api/invoiceitems/create?api-version=2026-03-25.dahlia
    assert "subscription" in InvoiceItemCreateParams.__annotations__
    assert "invoice" in InvoiceItemCreateParams.__annotations__


@pytest.mark.parametrize(
    ("cls", "field"),
    [
        # Checkout Session — handle_checkout_completed
        (stripe.checkout.Session, "metadata"),
        (stripe.checkout.Session, "customer"),
        (stripe.checkout.Session, "subscription"),
        # Subscription — handle_subscription_updated / _get_sub_period
        (stripe.Subscription, "id"),
        (stripe.Subscription, "status"),
        (stripe.Subscription, "items"),
        (stripe.Subscription, "billing_cycle_anchor"),
        (stripe.Subscription, "cancel_at"),
        (stripe.Subscription, "canceled_at"),
        (stripe.Subscription, "ended_at"),
        # SubscriptionItem — where the billing period lives post-Basil
        (stripe.SubscriptionItem, "price"),
        (stripe.SubscriptionItem, "current_period_start"),
        (stripe.SubscriptionItem, "current_period_end"),
        # Invoice
        (stripe.Invoice, "id"),
        (stripe.Invoice, "parent"),
        (stripe.Invoice, "period_start"),
        (stripe.Invoice, "period_end"),
        # Distinguishes a renewal from a signup invoice; without it the handler
        # cannot tell whether a period is closing or opening.
        (stripe.Invoice, "billing_reason"),
    ],
)
def test_field_read_by_billing_service_still_exists(cls: type, field: str) -> None:
    """Fail loudly when Stripe moves a field the service depends on."""
    assert field in (getattr(cls, "__annotations__", {}) or {}), (
        f"{cls.__name__}.{field} is gone from the SDK — billing_service reads it. "
        "Check Stripe's API changelog for where it moved."
    )


@pytest.mark.parametrize(
    ("cls", "field"),
    [
        (stripe.Invoice, "subscription"),
        (stripe.Subscription, "current_period_start"),
    ],
)
def test_relocated_fields_are_still_absent(cls: type, field: str) -> None:
    """Guard the two fields whose relocation drove this module's accessors.

    If one of these reappears, the SDK or pin moved backwards and the accessors
    should be revisited rather than silently preferring the legacy path.
    """
    assert field not in (getattr(cls, "__annotations__", {}) or {})


# ---------------------------------------------------------------------------
# 2. The accessor
# ---------------------------------------------------------------------------


def test_reads_subscription_id_from_the_dahlia_location() -> None:
    assert _invoice_subscription_id(_invoice(_DAHLIA_INVOICE)) == _SUB_ID


def test_falls_back_to_the_legacy_top_level_field() -> None:
    """Keeps working if the webhook endpoint is pinned to a pre-Basil version."""
    assert _invoice_subscription_id(_invoice(_LEGACY_INVOICE)) == _SUB_ID


def test_returns_none_for_an_invoice_with_no_subscription() -> None:
    assert _invoice_subscription_id(_invoice(_ONE_OFF_INVOICE)) is None


def test_unwraps_an_expanded_subscription_object() -> None:
    """``subscription`` may be expanded into a full object rather than an ID."""
    payload = {
        "id": "in_EXPANDED",
        "object": "invoice",
        "parent": {
            "type": "subscription_details",
            "subscription_details": {"subscription": {"id": _SUB_ID, "object": "subscription"}},
        },
    }
    assert _invoice_subscription_id(_invoice(payload)) == _SUB_ID


# ---------------------------------------------------------------------------
# 3. Handlers act on a pinned-version payload
# ---------------------------------------------------------------------------


@pytest.fixture
def svc() -> BillingService:
    """A BillingService with the repo and session stubbed out."""
    service = BillingService(MagicMock())
    service._repo = AsyncMock()
    service._decision_ledger = AsyncMock()
    service._session = AsyncMock()
    return service


def _subscription(plan: SubscriptionPlan = SubscriptionPlan.STARTUP) -> Subscription:
    now = datetime(2026, 7, 28, tzinfo=timezone.utc)
    return Subscription(
        id=uuid4(),
        org_id=uuid4(),
        plan=plan,
        status=SubscriptionStatus.ACTIVE,
        stripe_customer_id="cus_TEST",
        stripe_subscription_id=_SUB_ID,
        current_period_start=now,
        current_period_end=datetime(2026, 8, 28, tzinfo=timezone.utc),
        created_at=now,
        updated_at=now,
    )


def _arrange_paid_invoice(svc: BillingService, monkeypatch: pytest.MonkeyPatch) -> Subscription:
    """Stub the repo reads and the two outbound Stripe calls on the paid path."""
    sub = _subscription()
    now = sub.current_period_start
    svc._repo.get_subscription_by_stripe_subscription.return_value = sub
    svc._repo.get_current_usage_record.return_value = UsageRecord(
        id=uuid4(),
        org_id=sub.org_id,
        period_start=now,
        period_end=sub.current_period_end,
        billed=False,
        created_at=now,
        updated_at=now,
    )
    monkeypatch.setattr(svc, "report_overages_to_stripe", AsyncMock(return_value=False))
    monkeypatch.setattr("app.services.billing_reporting_service.BillingReportingService.stage", AsyncMock())
    monkeypatch.setattr(svc, "calculate_unreported_overages", AsyncMock(return_value=OverageDetail()))
    item = MagicMock(current_period_start=1790000000, current_period_end=1792592000)
    monkeypatch.setattr(
        stripe.Subscription, "retrieve", lambda *a, **k: MagicMock(status="active", items=MagicMock(data=[item]))
    )
    return sub


async def test_invoice_paid_marks_the_period_billed(svc: BillingService, monkeypatch: pytest.MonkeyPatch) -> None:
    """The regression: this never ran, so history showed 'pending' forever."""
    sub = _arrange_paid_invoice(svc, monkeypatch)

    await svc.handle_invoice_paid({"object": _invoice(_DAHLIA_INVOICE)})

    svc._decision_ledger.check_close.assert_awaited_once_with(sub.org_id, sub.current_period_start)
    assert svc._repo.get_subscription_by_stripe_subscription.await_args_list == [
        call(_SUB_ID),
        call(_SUB_ID, lock=True),
    ]
    assert svc._repo.mark_billed.await_count == 1, "a renewal must mark the closing period billed"
    assert svc._repo.advance_period.await_count == 1, "invoice.paid must advance the billing period"


async def test_signup_invoice_leaves_the_new_period_open(svc: BillingService, monkeypatch: pytest.MonkeyPatch) -> None:
    """A signup invoice opens a period; closing it would forfeit a month of overage.

    ``calculate_unreported_overages`` returns nothing once a record is billed, so
    marking the just-created period billed makes every overage unit the customer
    accrues that month permanently unbillable.
    """
    _arrange_paid_invoice(svc, monkeypatch)

    await svc.handle_invoice_paid({"object": _invoice(_SIGNUP_INVOICE)})

    assert svc._repo.mark_billed.await_count == 0, "signup must not close the period it opened"
    # The rest of the handler still runs: the period is refreshed and left billable.
    assert svc._repo.advance_period.await_count == 1


@pytest.mark.parametrize(
    ("billing_reason", "closes_period"),
    [
        ("subscription_cycle", True),  # renewal — the period genuinely ended
        ("subscription_create", False),  # signup
        ("subscription_update", False),  # mid-cycle proration
        ("subscription_threshold", False),  # billing threshold reached mid-cycle
        ("manual", False),  # one-off invoice raised against the customer
        (None, False),  # unknown shape: prefer a stale label over lost revenue
    ],
)
async def test_only_a_renewal_closes_the_billing_period(
    svc: BillingService,
    monkeypatch: pytest.MonkeyPatch,
    billing_reason: str | None,
    closes_period: bool,
) -> None:
    _arrange_paid_invoice(svc, monkeypatch)
    payload = {**_DAHLIA_INVOICE}
    if billing_reason is None:
        payload.pop("billing_reason")
    else:
        payload["billing_reason"] = billing_reason

    await svc.handle_invoice_paid({"object": _invoice(payload)})

    assert (svc._repo.mark_billed.await_count == 1) is closes_period


async def test_invoice_payment_failed_marks_past_due(svc: BillingService) -> None:
    sub = _subscription()
    svc._repo.get_subscription_by_stripe_subscription.return_value = sub
    svc._repo.invoice_already_billed.return_value = False

    await svc.handle_invoice_payment_failed({"object": _invoice(_DAHLIA_INVOICE)})

    svc._repo.update_subscription.assert_awaited_once_with(sub.org_id, status=SubscriptionStatus.PAST_DUE.value)


async def test_invoice_created_reaches_the_overage_sweep(svc: BillingService, monkeypatch: pytest.MonkeyPatch) -> None:
    """The last-chance sweep that kept each period's trailing overage billable."""
    sub = _arrange_paid_invoice(svc, monkeypatch)
    monkeypatch.setattr(svc, "calculate_unreported_overages", AsyncMock(return_value=OverageDetail(total_cost=1)))
    monkeypatch.setattr(stripe.Invoice, "retrieve", lambda *a, **k: MagicMock(status="draft"))
    reporter = AsyncMock(return_value=False)
    monkeypatch.setattr(svc, "report_overages_to_stripe", reporter)

    await svc.handle_invoice_created({"object": _invoice(_DAHLIA_INVOICE)})

    svc._repo.get_subscription_by_stripe_subscription.assert_has_awaits([call(_SUB_ID), call(_SUB_ID, lock=True)])
    reporter.assert_awaited_once_with(
        sub.org_id, period_start=sub.current_period_start, invoice_id=_DAHLIA_INVOICE["id"]
    )


@pytest.mark.parametrize(
    "handler_name",
    ["handle_invoice_created", "handle_invoice_paid", "handle_invoice_payment_failed"],
)
async def test_handlers_skip_invoices_with_no_subscription(svc: BillingService, handler_name: str) -> None:
    """One-off invoices must still be ignored, not treated as subscription renewals."""
    await getattr(svc, handler_name)({"object": _invoice(_ONE_OFF_INVOICE)})

    svc._repo.get_subscription_by_stripe_subscription.assert_not_awaited()


@pytest.mark.parametrize("bounds", [(None, None), (0, 1), (2, 1), (1, 1), ("1", 2), (True, 2)])
def test_renewal_period_cannot_fall_back_to_current_subscription(bounds):
    start, end = bounds
    with pytest.raises(PandaProbeError, match="no valid billing period"):
        _invoice_period(_invoice({**_DAHLIA_INVOICE, "period_start": start, "period_end": end}))


@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_mismatched_history_is_not_marked_billed(svc, monkeypatch, missing):
    _arrange_paid_invoice(svc, monkeypatch)
    usage = svc._repo.get_current_usage_record.return_value
    if missing:
        svc._repo.get_current_usage_record.return_value = None
    else:
        usage.period_end = datetime(2026, 9, 28, tzinfo=timezone.utc)
    with pytest.raises(PandaProbeError, match="reconciliation required"):
        await svc.handle_invoice_paid({"object": _invoice(_DAHLIA_INVOICE)})
    svc._repo.mark_billed.assert_not_awaited()


async def test_invoice_commit_finishes_before_overage_lock_release(svc, monkeypatch):
    _arrange_paid_invoice(svc, monkeypatch)
    sequence = []

    async def commit():
        sequence.append("commit")

    async def release(org_id):
        sequence.append("release")

    svc._session.commit.side_effect = commit
    monkeypatch.setattr(svc, "release_overage_lock", release)
    await svc.handle_invoice_paid({"object": _invoice(_DAHLIA_INVOICE)})
    assert sequence[:2] == ["commit", "release"]


async def test_pending_decisions_block_invoice_close(svc, monkeypatch):
    from app.registry.exceptions import ConflictError

    _arrange_paid_invoice(svc, monkeypatch)
    svc._decision_ledger.check_close.side_effect = ConflictError("in flight")
    with pytest.raises(ConflictError):
        await svc.handle_invoice_paid({"object": _invoice(_DAHLIA_INVOICE)})
    svc._repo.mark_billed.assert_not_awaited()
    svc._repo.advance_period.assert_not_awaited()

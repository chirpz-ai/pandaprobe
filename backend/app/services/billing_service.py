"""Billing service: Stripe integration and overage calculations.

Handles checkout session creation, overage billing, and Stripe
webhook event processing for subscription lifecycle management.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import redis.asyncio as aioredis
import stripe
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.billing.entities import (
    BillingReport,
    BillingResponse,
    CategoryUsage,
    OverageDetail,
    Subscription,
    UsageRecord,
)
from app.core.billing.plans import get_plan_config, overage_by_item, plan_pricing, usd_cents
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.billing_report_repo import BillingReportRepository
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.redis.locks import acquire_owned_lock, release_owned_lock
from app.logging import logger
from app.registry.constants import (
    OVERAGE_LOCK_PREFIX,
    OVERAGE_LOCK_TTL,
    SubscriptionPlan,
    SubscriptionStatus,
)
from app.registry.exceptions import ConflictError, NotFoundError, PandaProbeError
from app.registry.settings import settings
from app.services.usage_service import UsageService

_stripe_configured = False

#: Transport config, applied once at first use (no network I/O). The SDK's own
#: default read timeout is 80s, which retries can multiply — long enough to wedge a Celery prefork child.
_STRIPE_TIMEOUT_S = 20
_STRIPE_MAX_RETRIES = 2

#: Must match the Stripe webhook endpoint's version, or payload and response shapes
#: diverge and moved fields read back as ``None``. See ``test_stripe_api_contract``.
STRIPE_API_VERSION = "2026-03-25.dahlia"

#: Only a renewal invoice can close a period on its own. A billing-cycle
#: reset requires independent confirmation from the current subscription.
_RENEWAL_BILLING_REASON = "subscription_cycle"


class StripeNotConfiguredError(PandaProbeError):
    """Raised when a Stripe operation is attempted without an API key.

    Surfacing this as its own error keeps a *configuration* fault from looking
    like a transient API fault: a missing key used to reach Stripe, come back
    401, and be retried, so a deploy that forgot the secret presented as an
    endless retry storm rather than an obvious misconfiguration.

    Subclasses ``PandaProbeError`` so the handler in ``main.py`` renders it as a
    503 instead of letting it escape as an unhandled 500 — which on the Stripe
    webhook route would make Stripe retry the delivery.
    """

    status_code = 503
    detail = "Billing is not configured on this deployment."


def _ensure_stripe_configured() -> None:
    """Assign the Stripe API key, version, timeout, and retry policy. Idempotent.

    Pure local assignment — this contacts nothing. ``RequestsClient`` is the
    SDK's HTTP *transport*, not an API client; constructing it only stores a
    timeout and the ``requests`` module. The first real network call happens
    later, at the ``stripe.*.create()`` that the caller makes.

    Runs once per process (guarded by ``_stripe_configured``), so the underlying
    ``requests.Session`` is reused and connection pooling to Stripe is preserved.
    """
    global _stripe_configured
    if _stripe_configured:
        return
    if not settings.STRIPE_SECRET_KEY:
        raise StripeNotConfiguredError(
            "STRIPE_SECRET_KEY is not set; this service cannot call Stripe. "
            "Cloud Run services that run billing tasks need the stripe-secret-key "
            "secret mounted (see worker_secret_env in the deploy Terraform)."
        )
    from stripe._http_client import RequestsClient

    stripe.api_key = settings.STRIPE_SECRET_KEY
    stripe.api_version = STRIPE_API_VERSION
    stripe.max_network_retries = _STRIPE_MAX_RETRIES
    stripe.default_http_client = RequestsClient(timeout=_STRIPE_TIMEOUT_S)
    _stripe_configured = True


def _resolve_plan_from_price_id(price_id: str) -> SubscriptionPlan | None:
    """Map a Stripe price ID to a local plan. Returns None if unrecognised."""
    mapping = {
        settings.STRIPE_STARTUP_PRICE_ID: SubscriptionPlan.STARTUP,
    }
    return mapping.get(price_id)


def _invoice_subscription_id(invoice: object) -> str | None:
    """Extract the subscription ID from a Stripe Invoice, or None if there is none.

    The same Basil-generation change that moved the billing period onto
    subscription items (see ``_get_sub_period``) also removed the Invoice's
    top-level ``subscription`` field, relocating it to
    ``parent.subscription_details.subscription``.

    Reading the old path against a Basil-or-later payload yields ``None``, which
    the invoice webhook handlers treat as "not a subscription invoice" and skip.
    That silently stopped every ``invoice.paid`` from marking its period billed.

    The legacy top-level path is kept as a fallback so this works against both
    shapes, which makes it safe regardless of the webhook endpoint's version.
    """
    parent = getattr(invoice, "parent", None)
    details = getattr(parent, "subscription_details", None)
    subscription = getattr(details, "subscription", None)
    if subscription is None:
        subscription = getattr(invoice, "subscription", None)
    # Either shape may hand back an expanded Subscription instead of a bare ID.
    if subscription is None or isinstance(subscription, str):
        return subscription
    return getattr(subscription, "id", None)


def _subscription_status(stripe_sub: object) -> SubscriptionStatus:
    """Map Stripe's effective state to the local access categories.

    Keep the existing active trial and past-due grace paths. Stripe paused,
    unpaid, incomplete, expired and unrecognized states grant no access.
    A delayed payment event alone cannot reactivate a suspended plan.
    """
    return {
        "active": SubscriptionStatus.ACTIVE,
        "trialing": SubscriptionStatus.ACTIVE,
        "past_due": SubscriptionStatus.PAST_DUE,
        "canceled": SubscriptionStatus.CANCELED,
    }.get(getattr(stripe_sub, "status", None), SubscriptionStatus.INCOMPLETE)


def _get_sub_period(stripe_sub: object) -> tuple[datetime, datetime]:
    """Extract billing period timestamps from a Stripe Subscription object.

    In API versions >= 2025-07-30.basil the top-level
    ``current_period_start``/``current_period_end`` fields were removed.
    The period now lives on each subscription *item*.
    """
    item = stripe_sub.items.data[0]  # type: ignore[attr-defined]
    return (
        datetime.fromtimestamp(item.current_period_start, tz=timezone.utc),
        datetime.fromtimestamp(item.current_period_end, tz=timezone.utc),
    )


def _invoice_window(invoice: object) -> tuple[datetime, datetime] | None:
    """Proration receipts may have no elapsed usage interval."""
    start = getattr(invoice, "period_start", None)
    end = getattr(invoice, "period_end", None)
    if type(start) is not int or type(end) is not int or not 0 < start < end:
        return None
    return datetime.fromtimestamp(start, timezone.utc), datetime.fromtimestamp(end, timezone.utc)


def _invoice_period(invoice: object) -> tuple[datetime, datetime]:
    """A renewal must identify the exact ending window."""
    window = _invoice_window(invoice)
    if window is None:
        raise PandaProbeError("Renewal invoice has no valid billing period; reconciliation required.")
    return window


def _amends_period(sub: Subscription, start: datetime, end: datetime) -> bool:
    """A change inside the active window requires the current Stripe subscription."""
    return sub.current_period_start <= start < sub.current_period_end and (
        start != sub.current_period_start or end != sub.current_period_end
    )


async def get_billing_overview(org_id: UUID, session: AsyncSession, redis_client: aioredis.Redis) -> BillingResponse:
    """Read usage and pricing for one period, including on deployments without Stripe credentials."""
    repo = BillingRepository(session)
    sub = await repo.get_subscription_by_org(org_id)
    if sub is None:
        raise NotFoundError("No subscription found for this organization.")

    usage = await repo.get_current_usage_record(org_id, sub.current_period_start)
    counts, projects = await UsageService(redis_client, session).billing_snapshot(
        org_id, sub.current_period_start, usage
    )
    total_events = sum(counts.values())
    reports = await BillingReportRepository(session).list_for_usage(usage.id) if usage else []
    pricing = reports[0].pricing if reports else plan_pricing(sub.plan)
    plan = get_plan_config(sub.plan)
    pay_as_you_go = bool(reports) or plan.pay_as_you_go
    if "included_events" in pricing:
        included = pricing["included_events"]
        remaining = None if included is None else max(0, included - total_events)
    else:
        # Category-priced periods can exhaust one allowance while another still has room.
        included = sum(pricing[category] for category in counts if category in pricing)
        remaining = sum(max(0, pricing[category] - count) for category, count in counts.items() if category in pricing)

    overage_events = sum(overage_by_item(counts, pricing).values()) if pay_as_you_go else 0
    rate = Decimal(pricing["unit_price"])
    # Stripe can confirm a later report before the earlier one advances the reported counters.
    reported_cents = sum(r.requests[item]["amount"] for r in reports for item in r.stripe_item_ids)
    if usage and not reports and pay_as_you_go:
        reported_cents = usd_cents(rate * sum(overage_by_item(usage.reported_counts, pricing).values()))
    # A rollback can lower live usage after a pooled charge has already been reserved.
    pending_reserved_cents = sum(
        r.requests["events"]["amount"] for r in reports if "events" in r.requests and "events" not in r.stripe_item_ids
    )
    estimated_cents = max(usd_cents(rate * overage_events), reported_cents + pending_reserved_cents)

    return BillingResponse(
        plan=sub.plan,
        period_start=sub.current_period_start.isoformat(),
        period_end=sub.current_period_end.isoformat(),
        base_price_cents=plan.monthly_price_cents,
        pay_as_you_go=pay_as_you_go,
        overage_unit_price=str(rate),
        traces=CategoryUsage(used=counts["traces"]),
        trace_evals=CategoryUsage(used=counts["trace_evals"]),
        session_evals=CategoryUsage(used=counts["session_evals"]),
        decision_trace_evals=CategoryUsage(used=counts["decision_trace_evals"]),
        decision_session_evals=CategoryUsage(used=counts["decision_session_evals"]),
        miner_events=sum(item["miner_events"] for item in projects),
        projects=projects,
        total_events=total_events,
        included_events=included,
        remaining_events=remaining,
        overage_events=overage_events,
        total_overage_cost=str(Decimal(estimated_cents) / 100),
        reported_overage_cost=str(Decimal(reported_cents) / 100),
        pending_overage_cost=str(Decimal(estimated_cents - reported_cents) / 100),
        estimated_total_cents=plan.monthly_price_cents + estimated_cents,
    )


class BillingService:
    """Orchestrates Stripe billing operations and overage calculations."""

    def __init__(self, session: AsyncSession, *, redis_client: aioredis.Redis | None = None) -> None:
        self._session = session
        self._repo = BillingRepository(session)
        self._decision_ledger = DecisionLedger(session)
        self._redis = redis_client
        self._overage_lock_tokens: dict[UUID, str] = {}
        _ensure_stripe_configured()

    async def _warm_sub_cache(self, org_id: UUID) -> None:
        """Best-effort: re-read subscription from DB and write to Redis cache.

        Exceptions are swallowed so a cache failure after a successful
        DB commit never propagates to the caller (which would delete the
        webhook idempotency key and trigger a spurious Stripe retry).
        """
        if self._redis is None:
            return
        try:
            await UsageService(self._redis, self._session).refresh_subscription_cache(org_id)
        except Exception:
            logger.warning("warm_sub_cache_failed", org_id=str(org_id))

    # -- Overage lock ---------------------------------------------------------

    async def acquire_overage_lock(self, org_id: UUID) -> bool:
        """Acquire a short-lived Redis lock to prevent concurrent overage reporting."""
        if self._redis is None:
            return True
        token = uuid4().hex
        acquired = await acquire_owned_lock(
            self._redis,
            f"{OVERAGE_LOCK_PREFIX}{org_id}",
            token,
            ttl=OVERAGE_LOCK_TTL,
        )
        if acquired:
            self._overage_lock_tokens[org_id] = token
        return acquired

    async def release_overage_lock(self, org_id: UUID) -> None:
        """Release the per-org overage reporting lock."""
        if self._redis is None:
            return
        token = self._overage_lock_tokens.get(org_id)
        if token is None:
            return
        await release_owned_lock(self._redis, f"{OVERAGE_LOCK_PREFIX}{org_id}", token)
        self._overage_lock_tokens.pop(org_id, None)

    @asynccontextmanager
    async def _overage_guard(self, org_id: UUID, *, required: bool) -> AsyncIterator[None]:
        """Hold the reporting lock through the transaction which changes its period."""
        if required and not await self.acquire_overage_lock(org_id):
            raise PandaProbeError("Overage reporting is busy. Retry the webhook.")
        try:
            yield
        finally:
            if required:
                await self.release_overage_lock(org_id)

    # -- Checkout & Portal ----------------------------------------------------

    async def create_checkout_session(
        self,
        org_id: UUID,
        plan: SubscriptionPlan,
        *,
        success_url: str,
        cancel_url: str,
    ) -> str:
        """Create a Stripe Checkout Session and return its URL.

        If the org already has a Stripe customer, reuse it.
        Otherwise Stripe auto-creates one from the checkout.
        """
        if plan != SubscriptionPlan.STARTUP:
            raise ValueError("Checkout is only available for STARTUP plans.")

        price_id = settings.STRIPE_STARTUP_PRICE_ID

        sub = await self._repo.get_subscription_by_org(org_id)

        params: dict = {
            "mode": "subscription",
            "line_items": [{"price": price_id, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "automatic_tax": {"enabled": True},
            "allow_promotion_codes": True,
            "metadata": {"org_id": str(org_id), "plan": plan.value},
        }
        if sub and sub.stripe_customer_id:
            params["customer"] = sub.stripe_customer_id

        checkout = stripe.checkout.Session.create(**params)
        return checkout.url  # type: ignore[return-value]

    async def create_portal_session(self, org_id: UUID, *, return_url: str) -> str:
        """Create a Stripe Customer Portal session for self-service management."""
        from app.registry.exceptions import ValidationError

        sub = await self._repo.get_subscription_by_org(org_id)
        if sub is None or sub.stripe_customer_id is None:
            raise ValidationError(
                "No billing account exists for this organization. Upgrade to a paid plan to access billing management."
            )

        session = stripe.billing_portal.Session.create(
            customer=sub.stripe_customer_id,
            return_url=return_url,
        )
        return session.url  # type: ignore[return-value]

    # -- Overage calculation --------------------------------------------------

    async def calculate_unreported_overages(
        self, org_id: UUID, *, period_start: datetime | None = None
    ) -> OverageDetail:
        """Calculate NEW overage charges not yet reported to Stripe.

        Uses a high-water mark (``reported_*_count``) to compute only
        the delta since the last successful report, preventing double-billing.
        """
        sub = await self._repo.get_subscription_by_org(org_id)
        if sub is None:
            return OverageDetail()

        usage = await self._repo.get_current_usage_record(org_id, period_start or sub.current_period_start)
        if usage is None or usage.billed:
            return OverageDetail()

        reports = await BillingReportRepository(self._session).list_for_usage(usage.id)
        if not reports and not get_plan_config(sub.plan).pay_as_you_go:
            return OverageDetail()
        pricing = reports[0].pricing if reports else plan_pricing(sub.plan)
        current = overage_by_item(usage.counts, pricing)
        reported = overage_by_item(usage.reported_counts, pricing)
        events = sum(max(0, units - reported[item]) for item, units in current.items())
        return OverageDetail(
            overage_events=events,
            total_cost=Decimal(pricing["unit_price"]) * events,
            snapshot_trace_count=usage.trace_count,
            snapshot_trace_eval_count=usage.trace_eval_count,
            snapshot_session_eval_count=usage.session_eval_count,
            snapshot_decision_trace_eval_count=usage.decision_trace_eval_count,
            snapshot_decision_session_eval_count=usage.decision_session_eval_count,
        )

    async def report_overages_to_stripe(
        self, org_id: UUID, *, period_start: datetime | None = None, invoice_id: str | None = None
    ) -> bool:
        """Reserve charges durably before attempting Stripe; failures remain retryable."""
        from app.services.billing_reporting_service import BillingReportingService

        sub = await self._repo.get_subscription_by_org(org_id)
        if sub is None or sub.stripe_customer_id is None:
            return False
        reporting = BillingReportingService(self._session)
        report = await reporting.stage(
            sub,
            period_start or sub.current_period_start,
            invoice_id=invoice_id,
        )
        await self._session.commit()
        return await reporting.deliver_safely(report.id) if report else False

    # -- Webhook event handlers -----------------------------------------------

    async def handle_checkout_completed(self, event_data: dict) -> None:
        """Process ``checkout.session.completed`` -- activate a paid subscription."""
        obj = event_data["object"]
        org_id = UUID(obj.metadata["org_id"])
        plan = SubscriptionPlan(obj.metadata["plan"])
        customer_id = obj.customer
        subscription_id = obj.subscription

        stripe_sub = await asyncio.to_thread(stripe.Subscription.retrieve, subscription_id)
        if _subscription_status(stripe_sub) == SubscriptionStatus.CANCELED:
            # A delayed checkout must not reinstate a terminated agreement.
            return
        period_start, period_end = _get_sub_period(stripe_sub)

        existing = await self._repo.get_subscription_by_org(org_id, lock=True)
        if existing and existing.stripe_subscription_id == subscription_id:
            # Checkout and its initial usage row commit together. Only the
            # billing handlers can close or amend a subsequent period.
            return
        if existing:
            await self._repo.update_subscription(
                org_id,
                plan=plan.value,
                status=_subscription_status(stripe_sub).value,
                stripe_customer_id=customer_id,
                stripe_subscription_id=subscription_id,
                current_period_start=period_start,
                current_period_end=period_end,
                canceled_at=None,
            )
        else:
            await self._repo.create_subscription(
                org_id=org_id,
                plan=plan,
                status=_subscription_status(stripe_sub),
                stripe_customer_id=customer_id,
                stripe_subscription_id=subscription_id,
                period_start=period_start,
                period_end=period_end,
            )

        await self._repo.get_or_create_usage_record(org_id, period_start, period_end)
        await self._session.commit()
        await self._warm_sub_cache(org_id)
        logger.info("checkout_completed", org_id=str(org_id), plan=plan.value)

    async def _still_current(self, sub: Subscription, subscription_id: str) -> bool:
        """Fence a provider lookup without holding the subscription lock during network I/O."""
        locked = await self._repo.get_subscription_by_stripe_subscription(subscription_id, lock=True)
        if locked is None or locked.org_id != sub.org_id:
            # The original agreement no longer owns this organization's usage.
            return False
        if locked != sub:
            # A different event changed this agreement during the read. Ask
            # for redelivery so the next attempt sees fresh provider state.
            raise PandaProbeError("Subscription changed during reconciliation. Retry the webhook.")
        return True

    async def _apply_period(
        self, sub: Subscription, start: datetime, end: datetime, *, live: object | None, draft: str | None = None
    ) -> BillingReport | None:
        """Apply an ordinary renewal or an independently confirmed change inside the open period."""
        from app.services.billing_reporting_service import BillingReportingService

        if not _amends_period(sub, start, end):
            await self._repo.advance_period(sub.org_id, start, end)
            return None
        if (
            getattr(live, "id", None) != sub.stripe_subscription_id
            or _get_sub_period(live) != (start, end)
            or start >= end
        ):
            raise ConflictError("Stripe has not confirmed these billing dates.")
        reset = start != sub.current_period_start
        if reset:
            # A plain overlap, even by one second, is never evidence of a reset.
            anchor = getattr(live, "billing_cycle_anchor", None)
            if type(anchor) is not int or anchor != start.timestamp() or start > datetime.now(timezone.utc):
                raise ConflictError("The overlapping period does not match the effective Stripe billing anchor.")
        else:
            cancel_at = getattr(live, "cancel_at", None)
            # Removing a scheduled cancellation restores the longer, original cycle.
            restored = end > sub.current_period_end and (
                cancel_at is None or (type(cancel_at) is int and cancel_at > end.timestamp())
            )
            if cancel_at != end.timestamp() and not restored:
                raise ConflictError("The period change does not match the effective Stripe cancellation date.")

        cutoff = start if reset else end
        await self._decision_ledger.amend_period(sub, cutoff, reset=reset)
        if self._redis is not None:
            await UsageService(self._redis, self._session).sync_to_database(
                sub.org_id, period_start=sub.current_period_start, period_end=sub.current_period_end
            )
        await self._repo.resize_open_period(sub, cutoff)
        if not reset:
            return None
        # As on cancellation, seal usage independently of Stripe collection.
        # The next cycle can start even when Stripe issues no immediate invoice.
        report = await BillingReportingService(self._session).stage(
            sub, sub.current_period_start, cycle_reset=True, invoice_id=draft
        )
        await self._repo.mark_billed(sub.org_id, sub.current_period_start, stripe_invoice_id=None)
        await self._repo.advance_period(sub.org_id, start, end)
        return report

    async def _sync_invoice_period(self, sub: Subscription, obj: object) -> UsageRecord:
        """Sync the ending period; missing or mismatched history needs reconciliation."""
        period_start, period_end = _invoice_period(obj)
        usage = await self._repo.get_current_usage_record(sub.org_id, period_start)
        # Legacy Redis keys identify a UTC day. Only the current subscription
        # can corroborate a missing row before restoring counters from Redis.
        if usage is None and (period_start, period_end) != (sub.current_period_start, sub.current_period_end):
            raise PandaProbeError("Invoice usage history is missing; reconciliation required.")
        if usage is not None and usage.period_end != period_end:
            raise PandaProbeError("Invoice period does not match usage history; reconciliation required.")
        if usage is not None and usage.billed:
            return usage
        await self._decision_ledger.check_close(sub.org_id, period_start)
        if self._redis is not None:
            await UsageService(self._redis, self._session).sync_to_database(
                sub.org_id, period_start=period_start, period_end=period_end
            )
            await self._session.flush()
        usage = await self._repo.get_current_usage_record(sub.org_id, period_start)
        if usage is None or usage.period_end != period_end:
            raise PandaProbeError("Invoice usage history is missing or mismatched; reconciliation required.")
        return usage

    async def handle_invoice_created(self, event_data: dict) -> None:
        """Process ``invoice.created`` -- last-chance overage capture.

        Stripe fires this ~1 hour before the invoice is finalized.
        Target this invoice while it is still draft. If it has finalized,
        preserve the charge as carryover for the next subscription invoice.
        """
        obj = event_data["object"]
        reason = getattr(obj, "billing_reason", None)
        if reason not in (_RENEWAL_BILLING_REASON, "subscription_update"):
            return
        subscription_id = _invoice_subscription_id(obj)
        if not subscription_id:
            return

        sub = await self._repo.get_subscription_by_stripe_subscription(subscription_id)
        if sub is None:
            return

        # A draft can be the first event for a reset. Only a confirmed new
        # anchor at the invoice boundary distinguishes it from a proration.
        window = _invoice_window(obj)
        live = None
        if window and window[0] == sub.current_period_start and window[1] < sub.current_period_end:
            live = await asyncio.to_thread(stripe.Subscription.retrieve, subscription_id)
            if _get_sub_period(live)[0] != window[1]:
                live = None
        if live is None and reason == "subscription_update":
            return
        if not await self._still_current(sub, subscription_id):
            return
        async with self._overage_guard(sub.org_id, required=True):
            if live is not None:
                from app.services.billing_reporting_service import BillingReportingService

                report = await self._apply_period(sub, *_get_sub_period(live), live=live, draft=obj.id)
                await self._repo.update_subscription(sub.org_id, status=_subscription_status(live).value)
                await self._session.commit()
                await self._warm_sub_cache(sub.org_id)
                if report:
                    await BillingReportingService(self._session).deliver_safely(report.id)
            else:
                usage = await self._sync_invoice_period(sub, obj)
                if not usage.billed:
                    await self.report_overages_to_stripe(
                        sub.org_id, period_start=usage.period_start, invoice_id=obj.id
                    )
                await self._session.commit()

        logger.info("invoice_created_overages_synced", org_id=str(sub.org_id))

    async def handle_invoice_paid(self, event_data: dict) -> None:
        """Close the invoice's ending period without billing a different month."""
        obj = event_data["object"]
        subscription_id = _invoice_subscription_id(obj)
        invoice_id = obj.id

        if not subscription_id:
            return

        sub = await self._repo.get_subscription_by_stripe_subscription(subscription_id)
        if sub is None:
            logger.warning("invoice_paid_unknown_subscription", subscription_id=subscription_id)
            return

        # Resolve the subscription before taking usage locks or staging charges.
        # Renewal and its reporting obligations are then committed together.
        stripe_sub = await asyncio.to_thread(stripe.Subscription.retrieve, subscription_id)
        new_start, new_end = _get_sub_period(stripe_sub)
        if not await self._still_current(sub, subscription_id):
            return

        # A signup or ordinary proration invoice must leave the active period open.
        reason = getattr(obj, "billing_reason", None)
        renewal = reason == _RENEWAL_BILLING_REASON
        amendment = _amends_period(sub, new_start, new_end)
        reset_receipt = _invoice_window(obj) if reason == "subscription_update" else None
        async with self._overage_guard(sub.org_id, required=renewal or amendment):
            if amendment:
                await self._apply_period(sub, new_start, new_end, live=stripe_sub)
            if renewal:
                from app.services.billing_reporting_service import BillingReportingService

                usage = await self._sync_invoice_period(sub, obj)
                if max(sub.current_period_start, new_start) < usage.period_end:
                    raise PandaProbeError("Renewal has no subsequent subscription period. Retry the webhook.")
                if not usage.billed:
                    await BillingReportingService(self._session).stage(
                        sub,
                        usage.period_start,
                        closing_invoice_id=invoice_id,
                    )
                    await self._repo.mark_billed(sub.org_id, usage.period_start, invoice_id)
                elif not usage.stripe_invoice_id:
                    reset_receipt = usage.period_start, usage.period_end
            if reset_receipt:
                # A reset invoice may arrive before or after the subscription
                # change. An ordinary proration cannot close or relabel usage.
                await BillingReportRepository(self._session).link_reset_invoice(
                    sub.org_id, subscription_id, *reset_receipt, invoice_id
                )
            # A delayed receipt can close its own month, but its lookup must
            # never create a new usage row for an older subscription snapshot.
            if new_start >= sub.current_period_start:
                if not amendment:
                    await self._repo.advance_period(sub.org_id, new_start, new_end)
                await self._repo.update_subscription(sub.org_id, status=_subscription_status(stripe_sub).value)
            await self._session.commit()
        await self._warm_sub_cache(sub.org_id)
        logger.info("invoice_paid", org_id=str(sub.org_id), invoice_id=invoice_id)

    async def handle_invoice_payment_failed(self, event_data: dict) -> None:
        """Process ``invoice.payment_failed`` -- mark subscription past due."""
        obj = event_data["object"]
        subscription_id = _invoice_subscription_id(obj)
        if not subscription_id:
            return

        sub = await self._repo.get_subscription_by_stripe_subscription(subscription_id, lock=True)
        if sub is None:
            return

        if sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE):
            return
        if await self._repo.invoice_already_billed(sub.org_id, obj.id):
            return
        await self._repo.update_subscription(sub.org_id, status=SubscriptionStatus.PAST_DUE.value)
        await self._session.commit()
        await self._warm_sub_cache(sub.org_id)
        logger.warning("invoice_payment_failed", org_id=str(sub.org_id))

    async def handle_subscription_updated(self, event_data: dict) -> None:
        """Process ``customer.subscription.updated`` -- plan/status changes."""
        obj = event_data["object"]
        subscription_id = obj.id
        sub = await self._repo.get_subscription_by_stripe_subscription(subscription_id)
        if sub is None:
            return

        items_obj = getattr(obj, "items", None)
        items = items_obj.data if items_obj else []
        period = None
        if items:
            first_item = items[0]
            if getattr(first_item, "current_period_start", None) and getattr(first_item, "current_period_end", None):
                period = _get_sub_period(obj)
                if period[0] < sub.current_period_start:
                    # Delayed snapshots cannot restore an older effective entitlement.
                    return

        mapped_status = _subscription_status(obj)
        access = (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE)
        amendment = bool(period and _amends_period(sub, *period))
        restoring = sub.status not in access and mapped_status in access
        live = None
        if restoring or amendment:
            # Event order is unspecified even within a single billing period.
            # Only the effective subscription can restore suspended access.
            live = await asyncio.to_thread(stripe.Subscription.retrieve, subscription_id)
            if restoring and (
                _subscription_status(live) != mapped_status or (period and _get_sub_period(live) != period)
            ):
                return
            if amendment and _get_sub_period(live) in (period, (sub.current_period_start, sub.current_period_end)):
                # A cancellation can already have been undone. Use the effective
                # status and dates together, never stale cancellation metadata.
                obj = live
                period = _get_sub_period(live)
                amendment = _amends_period(sub, *period)
                mapped_status = _subscription_status(live)
                items = live.items.data

        canceled_at = getattr(obj, "canceled_at", None)
        updates: dict = {
            "status": mapped_status.value,
            "canceled_at": datetime.fromtimestamp(canceled_at, tz=timezone.utc) if canceled_at else None,
        }
        price = getattr(items[0], "price", None) if items else None
        if price and price.id:
            resolved_plan = _resolve_plan_from_price_id(price.id)
            if resolved_plan:
                updates["plan"] = resolved_plan.value
            else:
                logger.warning("subscription_updated_unknown_price", org_id=str(sub.org_id), price_id=price.id)
        if not await self._still_current(sub, subscription_id):
            return
        async with self._overage_guard(sub.org_id, required=amendment):
            if period:
                # Keep the subscription lock if the period conflicts with history.
                # A rejected date change must still honor a simultaneous suspension.
                try:
                    async with self._session.begin_nested():
                        await self._apply_period(sub, *period, live=live)
                except ConflictError:
                    if sub.status in access and mapped_status not in access:
                        await self._repo.update_subscription(sub.org_id, status=mapped_status.value)
                        await self._session.commit()
                        await self._warm_sub_cache(sub.org_id)
                    raise

            await self._repo.update_subscription(sub.org_id, **updates)
            await self._session.commit()
        await self._warm_sub_cache(sub.org_id)

        plan_label = updates.get("plan", sub.plan)
        logger.info(
            "subscription_updated",
            org_id=str(sub.org_id),
            status=mapped_status.value,
            plan=plan_label,
        )

    async def handle_subscription_deleted(self, event_data: dict) -> None:
        """Seal usage before delivery. Retry cannot close an unrelated replacement subscription."""
        from app.services.billing_reporting_service import BillingReportingService

        obj = event_data["object"]
        subscription_id = obj.id
        sub = await self._repo.get_subscription_by_stripe_subscription(subscription_id, lock=True)
        if sub is None:
            return

        if sub.stripe_customer_id:
            event_org = sub.org_id
            if not await self.acquire_overage_lock(event_org):
                raise PandaProbeError("Overage reporting is busy. Retry the cancellation webhook.")
            try:
                # Admission and publication take a SHARE lock on the
                # subscription. No settlement can slip between the final
                # snapshot and the paid period's billing fence.
                if self._redis is not None:
                    await UsageService(self._redis, self._session).sync_to_database(sub.org_id)
                    await self._session.flush()
                usage = await self._repo.get_current_usage_record(sub.org_id, sub.current_period_start)
                if usage and not usage.billed:
                    # Deletion can precede the scheduling or rescheduling update.
                    # Extend an earlier cutoff only if the final item confirms
                    # that this is still the same Stripe period.
                    ended_at = getattr(obj, "ended_at", None)
                    if type(ended_at) is int:
                        cutoff = datetime.fromtimestamp(ended_at, timezone.utc)
                        rescheduled = (
                            cutoff > sub.current_period_end
                            and getattr(getattr(obj, "items", None), "data", None)
                            and _get_sub_period(obj) == (sub.current_period_start, cutoff)
                        )
                        if sub.current_period_start < cutoff < sub.current_period_end or rescheduled:
                            await self._repo.resize_open_period(sub, cutoff)
                    reporting = BillingReportingService(self._session)
                    report = await reporting.stage(sub, sub.current_period_start)
                    await self._repo.mark_billed(sub.org_id, sub.current_period_start, stripe_invoice_id=None)
                    if report:
                        # Preserve the final report's original destination.
                        # Commit both the obligation and billing fence before
                        # Stripe I/O. A crash leaves a recoverable intent.
                        await self._session.commit()
                        await reporting.deliver_safely(report.id)
                        sub = await self._repo.get_subscription_by_stripe_subscription(subscription_id, lock=True)
                        if sub is None:
                            return
            finally:
                await self.release_overage_lock(event_org)

        now = datetime.now(timezone.utc)
        await self._repo.update_subscription(
            sub.org_id,
            plan=SubscriptionPlan.HOBBY.value,
            status=SubscriptionStatus.ACTIVE.value,
            stripe_subscription_id=None,
            canceled_at=now,
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )

        await self._repo.create_usage_record(sub.org_id, now, now + timedelta(days=30))
        await self._session.commit()
        await self._warm_sub_cache(sub.org_id)
        logger.info("subscription_deleted_downgraded", org_id=str(sub.org_id))

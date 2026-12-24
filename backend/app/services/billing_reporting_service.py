"""Reserve overage charges transactionally and deliver them independently to Stripe.

Closing a usage period does not erase these obligations. Stripe requests are frozen
before sending; retries never recalculate an already reserved charge from live usage.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import islice
from uuid import UUID, uuid4

import stripe
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.billing.entities import USAGE_COUNTERS, BillingReport, Subscription
from app.core.billing.plans import get_plan_config, overage_by_item, plan_pricing, usd_cents
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.billing_report_repo import BillingReportRepository
from app.logging import logger
from app.registry.constants import SubscriptionPlan
from app.registry.exceptions import PandaProbeError

_DESCRIPTIONS = {
    "events": "Event overage",
    "traces": "Trace overage",
    "trace_evals": "Trace eval overage",
    "session_evals": "Session eval overage",
}
_SAFE_RETRY_AGE = timedelta(hours=23)


class BillingReportingService:
    """Database-backed reporting; no broker message is the sole copy of a charge."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = BillingReportRepository(session)

    async def stage(
        self,
        sub: Subscription,
        period_start: datetime,
        *,
        invoice_id: str | None = None,
        closing_invoice_id: str | None = None,
        cycle_reset: bool = False,
        allow_closed: bool = False,
    ) -> BillingReport | None:
        """Reserve only unaccounted usage; commit alongside the caller's period update."""
        usage = await self._repo.lock_usage(sub.org_id, period_start)
        if usage is None or (usage.billed and not allow_closed):
            return None
        previous = await self._repo.list_for_usage(usage.id)
        if closing_invoice_id:
            existing = next((r for r in previous if r.closing_invoice_id == closing_invoice_id), None)
            if existing:
                return existing

        plan = get_plan_config(sub.plan)
        # Contract customers can still receive a reset invoice. Their price
        # snapshot has no event overage, but the receipt needs a period.
        contract_reset = cycle_reset and sub.plan == SubscriptionPlan.ENTERPRISE and bool(sub.stripe_customer_id)
        if not plan.pay_as_you_go and not previous and not contract_reset:
            return None
        pricing = previous[0].pricing if previous else plan_pricing(sub.plan)
        customer = previous[0].stripe_customer_id if previous else sub.stripe_customer_id
        subscription = previous[0].stripe_subscription_id if previous else sub.stripe_subscription_id
        if not customer:
            raise PandaProbeError("Cannot reserve billing usage without its Stripe customer.")

        report_id = uuid4()
        requests = {}
        # Include durable reservations even when an earlier delivery is still pending.
        snapshots = [usage.reported_counts, *(report.snapshot_counts for report in previous)]
        counts = usage.counts
        if "included_events" in pricing:
            # A dispatch rollback can reduce one category while another grows.
            # Pool whole snapshots so a change in mix alone cannot create a charge.
            reserved = max(snapshots, key=lambda snapshot: sum(snapshot.values()))
        else:
            reserved = {category: max(s[category] for s in snapshots) for category in counts}
            counts = {category: max(count, reserved[category]) for category, count in counts.items()}
        before = overage_by_item(reserved, pricing)
        after = overage_by_item(counts, pricing)
        rate = Decimal(pricing["unit_price"])
        for category, overage in after.items():
            units = overage - before[category]
            if units <= 0:
                continue
            if category == "events":
                # Round cumulative amounts so repeated small reports retain fractional cents.
                amount = usd_cents(rate * overage) - usd_cents(rate * before[category])
                if not amount:
                    continue
                from_count, to_count = sum(reserved.values()), sum(counts.values())
            else:
                amount = usd_cents(rate * units)
                from_count, to_count = reserved[category], counts[category]
            description = _DESCRIPTIONS[category]
            requests[category] = {
                "customer": customer,
                "currency": "usd",
                "amount": amount,
                "description": f"{description} ({units} units @ ${pricing['unit_price']}/unit); {usage.period_start.date()} to {usage.period_end.date()}",
                "period": {"start": int(usage.period_start.timestamp()), "end": int(usage.period_end.timestamp())},
                "metadata": {
                    "pp_report_id": str(report_id),
                    "category": category,
                    "org_id": str(sub.org_id),
                    "from_count": str(from_count),
                    "to_count": str(to_count),
                },
                "idempotency_key": f"pp:report:{report_id}:{category}",
                **({"subscription": subscription} if subscription else {}),
                **({"invoice": invoice_id} if invoice_id else {}),
            }
        if not requests and not closing_invoice_id and not cycle_reset:
            return None
        snapshot = dict(
            usage_record_id=usage.id,
            stripe_customer_id=customer,
            stripe_subscription_id=subscription,
            pricing=pricing,
            **{f"snapshot_{counter}": counts[key] for key, counter in USAGE_COUNTERS.items()},
        )
        if cycle_reset:
            # Stripe can reset a cycle without issuing an invoice. Keep a
            # non-deliverable marker for late counters, separate from any
            # overage request whose delivery status changes independently.
            await self._repo.create(**snapshot, requests={}, status="cycle_reset")
            if not requests:
                return None
        # An empty closure marker enrolls this period for bounded late-counter checks.
        return await self._repo.create(
            **snapshot,
            id=report_id,
            closing_invoice_id=closing_invoice_id,
            requests=requests,
            status="pending" if requests else "reported",
        )

    async def _review(self, report: BillingReport, reason: str) -> None:
        await self._repo.update(report.id, status="needs_review", last_error=reason)
        await self._session.commit()
        logger.error("billing_report_needs_review", report_id=str(report.id), reason=reason)

    def _find_existing(self, report: BillingReport, category: str, attempted: datetime) -> stripe.InvoiceItem | None:
        """Find a prior success after idempotency expiry; absence is not proof of failure."""
        candidates = stripe.InvoiceItem.list(
            customer=report.stripe_customer_id, created={"gte": int(attempted.timestamp()) - 60}, limit=100
        ).auto_paging_iter()
        # Bound recovery work too. An inconclusive scan goes to review, never to
        # a blind new charge or an unbounded task occupying a worker child.
        for item in islice(candidates, 1000):
            if item.metadata.get("pp_report_id") == str(report.id) and item.metadata.get("category") == category:
                if item.amount != report.requests[category]["amount"] or item.currency != "usd":
                    raise PandaProbeError("Recovered Stripe item does not match the reserved charge.")
                return item
        return None

    async def deliver(self, report_id: UUID) -> bool:
        """Deliver a bounded (at most three items) report with crash-safe request identities."""
        while True:
            report = await self._repo.lock_report(report_id)
            if report is None or report.status != "pending":
                await self._session.rollback()
                return False
            category = next((c for c in report.requests if c not in report.stripe_item_ids), None)
            if category is None:
                await self._repo.finish(report)
                await self._session.commit()
                return True
            params = dict(report.requests[category])
            now = datetime.now(timezone.utc)
            attempted_str = report.attempted_at.get(category)

            if attempted_str is None:
                # Choose the destination before freezing the first request. Late draft
                # events become carryover; an already-attempted request never changes here.
                if params.get("invoice"):
                    invoice = stripe.Invoice.retrieve(params["invoice"])
                    if invoice.status != "draft":
                        params.pop("invoice")
                if not params.get("invoice") and report.stripe_subscription_id:
                    sub = await BillingRepository(self._session).get_subscription_by_org(
                        UUID(params["metadata"]["org_id"])
                    )
                    if (
                        sub is None
                        or sub.stripe_subscription_id != report.stripe_subscription_id
                        or sub.status == "CANCELED"
                    ):
                        await self._review(
                            report, "No continuing subscription to collect carryover; reconcile explicitly."
                        )
                        return False
                await self._repo.update(
                    report.id,
                    requests={**report.requests, category: params},
                    attempted_at={**report.attempted_at, category: now.isoformat()},
                )
                # Persist intent BEFORE network I/O. Reacquire the row lock after commit;
                # another worker may finish it meanwhile, in which case we exit above.
                await self._session.commit()
                continue

            attempted = datetime.fromisoformat(attempted_str)
            if now - attempted >= _SAFE_RETRY_AGE:
                try:
                    item = self._find_existing(report, category, attempted)
                except PandaProbeError as exc:
                    await self._review(report, str(exc))
                    return False
                if item is None:
                    await self._review(
                        report, "Stripe outcome unknown beyond safe idempotency window; do not blindly charge again."
                    )
                    return False
            else:
                try:
                    item = stripe.InvoiceItem.create(**params)
                except stripe.InvalidRequestError as exc:
                    # A definitive rejection because the target finalized (not a timeout)
                    # can be retried as carryover. A cached success would have returned it.
                    if params.get("invoice") and (exc.code == "invoice_not_editable" or exc.param == "invoice"):
                        invoice = stripe.Invoice.retrieve(params["invoice"])
                        if invoice.status != "draft":
                            params.pop("invoice")
                            params["idempotency_key"] += ":carryover"
                            attempts = dict(report.attempted_at)
                            attempts.pop(category)
                            await self._repo.update(
                                report.id, requests={**report.requests, category: params}, attempted_at=attempts
                            )
                            await self._session.commit()
                            continue
                    raise
            await self._repo.update(report.id, stripe_item_ids={**report.stripe_item_ids, category: item.id})
            await self._session.commit()

    async def deliver_safely(self, report_id: UUID) -> bool:
        """Keep durable failures retryable without turning Stripe downtime into failed renewal."""
        try:
            return await self.deliver(report_id)
        except Exception as exc:
            await self._session.rollback()
            report = await self._repo.lock_report(report_id)
            if report is not None and report.status == "pending":
                await self._repo.update(report.id, last_error=str(exc)[:2000])
                await self._session.commit()
            else:
                await self._session.rollback()
            logger.exception("billing_report_delivery_failed", report_id=str(report_id))
            return False

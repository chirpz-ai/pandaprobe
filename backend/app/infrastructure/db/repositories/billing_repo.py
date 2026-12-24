"""PostgreSQL repository for subscriptions and usage records."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.billing.entities import Subscription, UsageHistoryRecord, UsageRecord
from app.infrastructure.db.models import (
    DecisionUsageModel,
    MinerMeterModel,
    ProjectModel,
    SubscriptionModel,
    UsageProjectModel,
    UsageRecordModel,
)
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.registry.constants import SubscriptionPlan, SubscriptionStatus
from app.registry.exceptions import ConflictError
from app.registry.settings import settings

_DEFAULT_PERIOD = timedelta(days=30)


class BillingRepository:
    """Concrete billing repository backed by PostgreSQL + SQLAlchemy."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # -- Subscriptions --------------------------------------------------------

    async def create_subscription(
        self,
        org_id: UUID,
        plan: SubscriptionPlan = SubscriptionPlan.HOBBY,
        *,
        status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
        period_start: datetime | None = None,
        period_end: datetime | None = None,
    ) -> Subscription:
        """Create a new subscription for an organization."""
        now = datetime.now(timezone.utc)
        start = period_start or now
        end = period_end or (now + _DEFAULT_PERIOD)
        row = SubscriptionModel(
            org_id=org_id,
            plan=plan.value,
            status=status.value,
            stripe_customer_id=stripe_customer_id,
            stripe_subscription_id=stripe_subscription_id,
            current_period_start=start,
            current_period_end=end,
        )
        self._session.add(row)
        await self._session.flush()
        return self._to_subscription(row)

    @staticmethod
    def development_renewal(row: SubscriptionModel, now: datetime) -> Subscription | None:
        """Project the same local window for read-only estimates and locked admission."""
        if not (
            settings.local_development
            and row.plan == SubscriptionPlan.DEVELOPMENT
            and row.status == SubscriptionStatus.ACTIVE
            and row.canceled_at is None
            and row.stripe_customer_id is None
            and row.stripe_subscription_id is None
            and row.current_period_end <= now
        ):
            return None
        # Keep the original cadence without creating empty records for
        # every 30-day period the server missed.
        elapsed = (now - row.current_period_end) // _DEFAULT_PERIOD
        renewal = BillingRepository._to_subscription(row)
        renewal.current_period_start = row.current_period_end + elapsed * _DEFAULT_PERIOD
        renewal.current_period_end = renewal.current_period_start + _DEFAULT_PERIOD
        return renewal

    async def ensure_development_period(self, org_id: UUID | ColumnElement[UUID]) -> None:
        """Catch up an offline local installation before taking shared admission locks."""
        if not settings.local_development:
            return
        now = datetime.now(timezone.utc)
        # PostgreSQL rechecks the predicates after waiting for a concurrent
        # renewal or plan change. Current periods never acquire a write lock.
        due = await self._session.scalar(
            select(SubscriptionModel)
            .where(
                SubscriptionModel.org_id == org_id,
                SubscriptionModel.plan == SubscriptionPlan.DEVELOPMENT,
                SubscriptionModel.current_period_end <= now,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if due is None or not (renewal := self.development_renewal(due, now)):
            return
        await DecisionLedger(self._session).check_close(due.org_id, due.current_period_start)
        await self.advance_period(due.org_id, renewal.current_period_start, renewal.current_period_end)

    async def get_subscription_by_org(self, org_id: UUID, *, lock: bool = False) -> Subscription | None:
        """Fetch the subscription, catching up expired local periods on first use."""
        stmt = select(SubscriptionModel).where(SubscriptionModel.org_id == org_id)
        if lock:
            stmt = stmt.with_for_update(key_share=True)
        row = (await self._session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        if row and settings.local_development and self.development_renewal(row, datetime.now(timezone.utc)):
            await self.ensure_development_period(org_id)
            await self._session.refresh(row)
        return self._to_subscription(row) if row else None

    async def get_subscription_by_stripe_customer(self, stripe_customer_id: str) -> Subscription | None:
        """Look up a subscription by Stripe customer ID."""
        stmt = select(SubscriptionModel).where(SubscriptionModel.stripe_customer_id == stripe_customer_id)
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return self._to_subscription(row) if row else None

    async def get_subscription_by_stripe_subscription(
        self, stripe_subscription_id: str, *, lock: bool = False
    ) -> Subscription | None:
        """Look up the current owner of an external subscription, optionally fencing admission."""
        stmt = select(SubscriptionModel).where(SubscriptionModel.stripe_subscription_id == stripe_subscription_id)
        if lock:
            stmt = stmt.with_for_update(key_share=True)
        row = (await self._session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        return self._to_subscription(row) if row else None

    async def update_subscription(self, org_id: UUID, **fields: object) -> Subscription | None:
        """Update subscription fields for an organization."""
        row = (
            await self._session.execute(select(SubscriptionModel).where(SubscriptionModel.org_id == org_id))
        ).scalar_one_or_none()
        if row is None:
            return None
        old_plan, old_status = row.plan, row.status
        for key, value in fields.items():
            if hasattr(row, key):
                setattr(row, key, value)
        await self._session.flush()
        if (old_plan, old_status) != (row.plan, row.status) and (
            row.plan == SubscriptionPlan.HOBBY
            or row.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE)
            or old_plan != row.plan
        ):
            from app.infrastructure.db.repositories.miner_repo import suspend_org

            await suspend_org(self._session, org_id)
        return self._to_subscription(row)

    async def list_subscriptions_by_plan(
        self, plan: SubscriptionPlan, *, status: SubscriptionStatus = SubscriptionStatus.ACTIVE
    ) -> list[Subscription]:
        """Return all active subscriptions for a given plan."""
        stmt = select(SubscriptionModel).where(
            SubscriptionModel.plan == plan.value,
            SubscriptionModel.status == status.value,
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [self._to_subscription(r) for r in rows]

    async def list_hobby_subscriptions_due_for_reset(self, now: datetime) -> list[Subscription]:
        """Return HOBBY subscriptions whose period has ended."""
        stmt = select(SubscriptionModel).where(
            SubscriptionModel.plan == SubscriptionPlan.HOBBY.value,
            SubscriptionModel.status == SubscriptionStatus.ACTIVE.value,
            SubscriptionModel.current_period_end <= now,
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [self._to_subscription(r) for r in rows]

    async def list_paid_subscriptions_active(self) -> list[Subscription]:
        """Return all active paid subscriptions (STARTUP, ENTERPRISE)."""
        stmt = select(SubscriptionModel).where(
            SubscriptionModel.plan != SubscriptionPlan.HOBBY.value,
            SubscriptionModel.status == SubscriptionStatus.ACTIVE.value,
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [self._to_subscription(r) for r in rows]

    async def list_all_active_org_ids(self) -> list[UUID]:
        """Return org IDs for all active subscriptions (any plan)."""
        stmt = select(SubscriptionModel.org_id).where(SubscriptionModel.status == SubscriptionStatus.ACTIVE.value)
        rows = (await self._session.execute(stmt)).scalars().all()
        return list(rows)

    async def list_paid_active_org_ids(self) -> list[UUID]:
        """Return active paid orgs with a Stripe customer for the overage worker."""
        stmt = select(SubscriptionModel.org_id).where(
            SubscriptionModel.plan != SubscriptionPlan.HOBBY.value,
            SubscriptionModel.status == SubscriptionStatus.ACTIVE.value,
            SubscriptionModel.stripe_customer_id.is_not(None),
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return list(rows)

    async def list_hobby_org_ids_due_for_reset(self, now: datetime) -> list[UUID]:
        """Return org IDs for HOBBY subscriptions whose period has ended."""
        stmt = select(SubscriptionModel.org_id).where(
            SubscriptionModel.plan == SubscriptionPlan.HOBBY.value,
            SubscriptionModel.status == SubscriptionStatus.ACTIVE.value,
            SubscriptionModel.current_period_end <= now,
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return list(rows)

    async def advance_period(self, org_id: UUID, new_start: datetime, new_end: datetime) -> None:
        """Open a non-overlapping period and its usage row in the same transaction.

        Both boundaries moving forward is insufficient: the new start could
        still fall inside the previous period. An exact replay is safe.
        """
        if new_start >= new_end:
            raise ConflictError("Invalid subscription period. Reconciliation required.")
        # A usage sync may already have opened this exact interval. Never
        # reuse a closed row or advance across a different recorded start.
        conflict = select(UsageRecordModel.id).where(
            UsageRecordModel.org_id == org_id,
            UsageRecordModel.period_start >= new_start,
            UsageRecordModel.period_start < new_end,
            or_(UsageRecordModel.period_start != new_start, UsageRecordModel.billed.is_(True)),
        )
        stmt = (
            update(SubscriptionModel)
            .where(
                SubscriptionModel.org_id == org_id,
                ~conflict.exists(),
                or_(
                    SubscriptionModel.current_period_end <= new_start,
                    and_(
                        SubscriptionModel.current_period_start == new_start,
                        SubscriptionModel.current_period_end == new_end,
                    ),
                ),
            )
            .values(
                current_period_start=new_start,
                current_period_end=new_end,
                updated_at=datetime.now(timezone.utc),
            )
            .returning(SubscriptionModel.id)
        )
        if await self._session.scalar(stmt) is None:
            raise ConflictError("Subscription period overlaps existing usage. Reconciliation required.")
        # A customer may send no traffic between subscription updates. A
        # delayed payment still needs an exact record for that idle period.
        await self.get_or_create_usage_record(org_id, new_start, new_end)

    async def resize_open_period(self, sub: Subscription, end: datetime) -> None:
        """Amend exactly the locked, unbilled period without replacing its counters or reports."""
        start = sub.current_period_start
        if end <= start:
            raise ConflictError("Invalid subscription period.")
        if end > sub.current_period_end and await self._session.scalar(
            select(UsageRecordModel.id)
            .where(
                UsageRecordModel.org_id == sub.org_id,
                UsageRecordModel.period_start > start,
                UsageRecordModel.period_start < end,
            )
            .limit(1)
        ):
            raise ConflictError("The amended subscription would overlap another usage period.")
        changed = await self._session.scalar(
            update(UsageRecordModel)
            .where(
                UsageRecordModel.org_id == sub.org_id,
                UsageRecordModel.period_start == start,
                UsageRecordModel.period_end == sub.current_period_end,
                UsageRecordModel.billed.is_(False),
            )
            .values(period_end=end)
            .returning(UsageRecordModel.id)
        )
        if changed is None:
            raise ConflictError("The current usage period is missing, closed or has changed.")
        await self.update_subscription(sub.org_id, current_period_end=end)

    # -- Usage records --------------------------------------------------------

    async def earlier_period_today(self, org_id: UUID, period_start: datetime) -> bool:
        """Has this UTC date's original counter key already been used for another period?"""
        midnight = period_start.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return bool(
            await self._session.scalar(
                select(
                    select(UsageRecordModel.id)
                    .where(
                        UsageRecordModel.org_id == org_id,
                        UsageRecordModel.period_start >= midnight,
                        UsageRecordModel.period_start < period_start,
                    )
                    .exists()
                )
            )
        )

    async def lock_usage_sync(self, usage_key: str) -> None:
        """Serialize reads of a period's Redis hash until commit, even before its first usage row exists."""
        await self._session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(usage_key, 0))))

    async def create_usage_record(
        self,
        org_id: UUID,
        period_start: datetime,
        period_end: datetime,
    ) -> UsageRecord:
        """Create a fresh usage record for a billing period."""
        row = UsageRecordModel(
            org_id=org_id,
            period_start=period_start,
            period_end=period_end,
        )
        self._session.add(row)
        await self._session.flush()
        return self._to_usage(row)

    async def get_current_usage_record(self, org_id: UUID, period_start: datetime) -> UsageRecord | None:
        """Fetch the usage record for the current billing period."""
        stmt = select(UsageRecordModel).where(
            UsageRecordModel.org_id == org_id,
            UsageRecordModel.period_start == period_start,
        )
        row = (await self._session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        return self._to_usage(row) if row else None

    async def get_or_create_usage_record(
        self, org_id: UUID, period_start: datetime, period_end: datetime
    ) -> UsageRecord:
        """Open a window once, even when the usage sync wins the insert race."""
        stmt = (
            pg_insert(UsageRecordModel)
            .values(org_id=org_id, period_start=period_start, period_end=period_end)
            .on_conflict_do_nothing(constraint="uq_usage_record_org_period")
            .returning(UsageRecordModel)
        )
        row = await self._session.scalar(stmt)
        if row is not None:
            return self._to_usage(row)
        existing = await self.get_current_usage_record(org_id, period_start)
        if existing is None or existing.period_end != period_end:
            raise ConflictError("Subscription period does not match usage history. Reconciliation required.")
        return existing

    async def invoice_already_billed(self, org_id: UUID, invoice_id: str) -> bool:
        """Recognize a late failure for an invoice already confirmed paid."""
        paid = select(UsageRecordModel.id).where(
            UsageRecordModel.org_id == org_id,
            UsageRecordModel.stripe_invoice_id == invoice_id,
            UsageRecordModel.billed.is_(True),
        )
        return bool(await self._session.scalar(select(paid.exists())))

    async def get_unbilled_usage_records(self, org_id: UUID) -> list[UsageRecord]:
        """Return all un-billed usage records for an org."""
        stmt = (
            select(UsageRecordModel)
            .where(
                UsageRecordModel.org_id == org_id,
                UsageRecordModel.billed.is_(False),
            )
            .order_by(UsageRecordModel.period_start)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [self._to_usage(r) for r in rows]

    async def upsert_usage_counters(
        self,
        org_id: UUID,
        period_start: datetime,
        period_end: datetime,
        *,
        trace_count: int | None = 0,
        trace_eval_count: int | None = 0,
        session_eval_count: int | None = 0,
    ) -> None:
        """Apply original counters, including late carryover, without touching decision or report fields.

        A missing Redis field is not an explicit zero. The latter can happen
        after a rollback, so never infer either value from a different counter.
        """
        supplied = dict(
            trace_count=trace_count, trace_eval_count=trace_eval_count, session_eval_count=session_eval_count
        )
        counts = {key: value for key, value in supplied.items() if value is not None}
        if not counts:
            return
        stmt = pg_insert(UsageRecordModel).values(
            org_id=org_id, period_start=period_start, period_end=period_end, **counts
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_usage_record_org_period",
            set_={**counts, "updated_at": datetime.now(timezone.utc)},
            where=or_(*(getattr(UsageRecordModel, key) != value for key, value in counts.items())),
        )
        await self._session.execute(stmt.returning(UsageRecordModel), execution_options={"populate_existing": True})

    async def project_counts(self, org_id: UUID, period_start: datetime) -> dict[str, int]:
        """Read the project attribution of the three original counters without trace content."""
        rows = await self._session.execute(
            select(
                UsageProjectModel.project_id,
                UsageProjectModel.trace_count,
                UsageProjectModel.trace_eval_count,
                UsageProjectModel.session_eval_count,
            ).where(UsageProjectModel.org_id == org_id, UsageProjectModel.period_start == period_start)
        )
        return {
            f"{project}:{category}": value
            for project, *values in rows
            for category, value in zip(("traces", "trace_evals", "session_evals"), values, strict=True)
            if value
        }

    async def save_project_counts(
        self, org_id: UUID, period_start: datetime, counters: dict[UUID, dict[str, int]]
    ) -> None:
        """Checkpoint an absolute Redis snapshot under the existing period synchronization lock."""
        if not counters:
            return
        records = [
            dict(
                org_id=org_id,
                period_start=period_start,
                project_id=project,
                trace_count=counts.get("traces", 0),
                trace_eval_count=counts.get("trace_evals", 0),
                session_eval_count=counts.get("session_evals", 0),
            )
            for project, counts in sorted(counters.items())
        ]
        insert = pg_insert(UsageProjectModel)
        keys = ("trace_count", "trace_eval_count", "session_eval_count")
        await self._session.execute(
            insert.on_conflict_do_update(
                index_elements=["org_id", "period_start", "project_id"],
                set_={key: insert.excluded[key] for key in keys},
                where=or_(*(getattr(UsageProjectModel, key) != insert.excluded[key] for key in keys)),
            ),
            records,
        )

    async def mark_billed(self, org_id: UUID, period_start: datetime, stripe_invoice_id: str | None) -> None:
        """Mark a usage record as billed with the Stripe invoice ID."""
        stmt = (
            update(UsageRecordModel)
            .where(
                UsageRecordModel.org_id == org_id,
                UsageRecordModel.period_start == period_start,
            )
            .values(billed=True, stripe_invoice_id=stripe_invoice_id)
        )
        await self._session.execute(stmt)

    async def update_reported_usage(
        self,
        org_id: UUID,
        period_start: datetime,
        *,
        reported_trace_count: int,
        reported_trace_eval_count: int,
        reported_session_eval_count: int,
        reported_decision_trace_eval_count: int | None = None,
        reported_decision_session_eval_count: int | None = None,
    ) -> None:
        """Advance the high-water mark after reporting overages to Stripe."""
        stmt = (
            update(UsageRecordModel)
            .where(
                UsageRecordModel.org_id == org_id,
                UsageRecordModel.period_start == period_start,
            )
            .values(
                reported_trace_count=reported_trace_count,
                reported_trace_eval_count=reported_trace_eval_count,
                reported_session_eval_count=reported_session_eval_count,
                reported_decision_trace_eval_count=func.coalesce(
                    reported_decision_trace_eval_count, UsageRecordModel.reported_decision_trace_eval_count
                ),
                reported_decision_session_eval_count=func.coalesce(
                    reported_decision_session_eval_count, UsageRecordModel.reported_decision_session_eval_count
                ),
            )
        )
        await self._session.execute(stmt)

    async def list_usage_history(self, org_id: UUID, *, limit: int = 12) -> list[UsageHistoryRecord]:
        """Return past periods and source-specific subtotals in one database snapshot."""
        total = UsageRecordModel.decision_trace_eval_count + UsageRecordModel.decision_session_eval_count
        projected = (
            select(func.sum(MinerMeterModel.traces + MinerMeterModel.sessions))
            .join(ProjectModel, ProjectModel.id == MinerMeterModel.project_id)
            .where(ProjectModel.org_id == org_id, MinerMeterModel.period_start == UsageRecordModel.period_start)
            .correlate(UsageRecordModel)
            .scalar_subquery()
        )
        # A deleted project or another decision source can leave the project
        # meters short. Read the durable source attribution only in that case.
        settled = (
            select(func.count())
            .select_from(DecisionUsageModel)
            .where(
                DecisionUsageModel.org_id == org_id,
                DecisionUsageModel.period_start == UsageRecordModel.period_start,
                DecisionUsageModel.status == "settled",
                DecisionUsageModel.source == "miner",
            )
            .correlate(UsageRecordModel)
            .scalar_subquery()
        )
        miner = case((total == 0, 0), (projected == total, total), else_=settled)
        stmt = (
            select(UsageRecordModel, miner)
            .where(UsageRecordModel.org_id == org_id)
            .order_by(UsageRecordModel.period_start.desc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        rows = await self._session.execute(stmt)
        return [UsageHistoryRecord(**self._to_usage(row).model_dump(), miner_events=count) for row, count in rows]

    # -- Member count helper --------------------------------------------------

    async def count_org_members(self, org_id: UUID) -> int:
        """Count active memberships for an organization."""
        from app.infrastructure.db.models import MembershipModel

        stmt = select(func.count()).where(MembershipModel.org_id == org_id)
        result = await self._session.execute(stmt)
        return result.scalar_one()

    # -- Mappers --------------------------------------------------------------

    @staticmethod
    def _to_subscription(row: SubscriptionModel) -> Subscription:
        return Subscription(
            id=row.id,
            org_id=row.org_id,
            plan=SubscriptionPlan(row.plan),
            status=SubscriptionStatus(row.status),
            stripe_customer_id=row.stripe_customer_id,
            stripe_subscription_id=row.stripe_subscription_id,
            current_period_start=row.current_period_start,
            current_period_end=row.current_period_end,
            canceled_at=row.canceled_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _to_usage(row: UsageRecordModel) -> UsageRecord:
        return UsageRecord(
            id=row.id,
            org_id=row.org_id,
            period_start=row.period_start,
            period_end=row.period_end,
            trace_count=row.trace_count,
            trace_eval_count=row.trace_eval_count,
            session_eval_count=row.session_eval_count,
            decision_trace_eval_count=row.decision_trace_eval_count,
            decision_session_eval_count=row.decision_session_eval_count,
            reported_trace_count=row.reported_trace_count,
            reported_trace_eval_count=row.reported_trace_eval_count,
            reported_session_eval_count=row.reported_session_eval_count,
            reported_decision_trace_eval_count=row.reported_decision_trace_eval_count,
            reported_decision_session_eval_count=row.reported_decision_session_eval_count,
            billed=row.billed,
            stripe_invoice_id=row.stripe_invoice_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

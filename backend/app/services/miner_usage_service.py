"""Local-only traffic estimates and reconciled customer usage analytics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.miner.entities import Estimate, overage_increment
from app.core.miner.forecast import estimate_id, forecast
from app.core.miner.policy import Policy
from app.infrastructure.db.models import (
    DECISION_ACTIVITY,
    DecisionAttemptDayModel as Archived,
    DecisionAttemptModel as Attempt,
    DecisionUsageModel as Usage,
    MinerPolicyModel as Miner,
    MinerTargetModel as Target,
)
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_forecast_repo import sample
from app.infrastructure.db.repositories.miner_repo import subscription
from app.registry.settings import settings
from app.services.usage_service import UsageService


class MinerUsage:
    """Read absolute project settlements. Expose aggregate organization allowance only."""

    def __init__(self, db: AsyncSession, redis, project: UUID):
        self.db = db
        self.project = project
        self.redis = redis
        self.usage = UsageService(redis, db)
        self.ledger = DecisionLedger(db)

    async def _terms(self):
        # Dashboard snapshots are read-only. The first writer opens this
        # exact window under lock and rechecks the approved estimate ID.
        sub, pricing = await subscription(self.db, self.project)
        return BillingRepository.development_renewal(sub, datetime.now(UTC)) or sub, pricing

    async def estimate(self, request: Estimate) -> dict:
        """Price a prospective change using seven full UTC days or a labeled volume example."""
        sub, pricing = await self._terms()
        balance = await self.ledger.balance(self.project, sub)
        return await self._forecast(request, sub, pricing, balance)

    async def _forecast(self, request, sub, pricing, balance: tuple[int, int, int]) -> dict:
        now = datetime.now(UTC)
        history = request.origin != "live"
        end = request.end if history else now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = request.start if history else end - timedelta(days=7)
        traffic = await sample(self.db, self.redis, self.project, request, start, end)
        counts = await self.usage.get_period_counts(sub.org_id, sub.current_period_start)
        traces, sessions, reserved = balance
        committed = traces + sessions
        projection = forecast(
            request,
            traffic,
            now=now,
            start=sub.current_period_start,
            end=sub.current_period_end,
            organization_events=sum(counts.values()),
            committed=committed,
            reserved=reserved,
        )
        base = projection["baseline"]
        additional = projection["additional_events"]
        included = pricing["included_events"]
        rate = Decimal(pricing["unit_price"]) if included is not None else Decimal(0)
        if projection["example"]:
            assumptions = "Example traffic is prorated over the remaining time in this period."
        elif history:
            assumptions = "Counts eligible completed tasks or whole settled sessions once in this window. Already covered work, missing evidence and concurrent changes can affect the total."
        else:
            assumptions = "Uses a blend of recent weekday and average activity. Session estimates include inactivity gaps and permitted reopens. Missing evidence and late activity can change usage."
        return dict(
            **projection,
            estimate_id=estimate_id(
                self.project,
                request.policy.with_default_rate(settings.miner_throughput(sub.org_id).requests_per_minute),
                sub.plan,
                pricing,
                sub.current_period_end,
                request,
            ),
            sample_start=start,
            sample_end=end,
            period_end=sub.current_period_end,
            allowance=included,
            unit_price=str(rate),
            plan=sub.plan,
            incremental_overage=str(overage_increment(base, additional, included, rate)),
            overage_without=str(overage_increment(0, base, included, rate)),
            overage_with=str(overage_increment(0, base + additional, included, rate)),
            assumptions=assumptions,
        )

    async def actual(self, origin: str | None = None) -> dict:
        """Break down the same settled events by day, kind and origin without summing twice."""
        sub, pricing = await self._terms()
        miner = await self.db.get(Miner, self.project)
        p = Policy.model_validate(miner.policy) if miner and miner.policy else Policy(uncapped=True)
        balance = await self.ledger.balance(self.project, sub)
        estimate = await self._forecast(Estimate(policy=p), sub, pricing, balance)
        traces, sessions, reserved = balance
        rows = await self.ledger.days(self.project, sub, traces, sessions)
        daily = {}
        kinds = {"decision_trace_evals": 0, "decision_session_evals": 0}
        origins = {"live": 0, "backfill": 0, "catch_up": 0}
        today = 0
        current_day = datetime.now(UTC).date()
        for when, source, trace_count, session_count in rows:
            kinds["decision_trace_evals"] += trace_count
            kinds["decision_session_evals"] += session_count
            origins[source] += trace_count + session_count
            if when == current_day:
                today += trace_count + session_count
            if not origin or origin == source:
                row = daily.setdefault(str(when), {"trace": 0, "session": 0})
                row["trace"] += trace_count
                row["session"] += session_count
        total = sum(kinds.values())
        cap = p.cap
        fraction = (total + reserved) / cap if cap else 0
        # A correction can occur in a different period from its first
        # settlement. Follow the same attribution as receipt compaction,
        # including the legacy fallback for an unstamped attempt.
        period = sub.current_period_start
        legacy = (
            select(Usage.scan_id)
            .where(
                Usage.project_id == self.project,
                Usage.org_id == sub.org_id,
                Usage.scan_id == Attempt.scan_id,
                Usage.period_start == period,
            )
            .correlate(Attempt)
            .exists()
        )
        recent = (
            select(Attempt.outcome, func.count(), func.count().filter(Attempt.retry))
            .where(
                Attempt.project_id == self.project,
                text(DECISION_ACTIVITY),
                or_(Attempt.period_start == period, and_(Attempt.period_start.is_(None), legacy)),
            )
            .group_by(Attempt.outcome)
        )
        archived = (
            select(Archived.outcome, func.sum(Archived.attempts), func.sum(Archived.retries))
            .where(
                Archived.project_id == self.project,
                Archived.org_id == sub.org_id,
                Archived.period_start == sub.current_period_start,
            )
            .group_by(Archived.outcome)
        )
        by_result = {}
        retried = 0
        # Compaction atomically moves attempts to day rows. One statement
        # observes either representation, even during a retention pass.
        for outcome, n, retries in await self.db.execute(union_all(recent, archived)):
            by_result[outcome] = by_result.get(outcome, 0) + n
            retried += retries
        skipped, deferred = (
            await self.db.execute(
                select(
                    func.count().filter(Target.quality.in_(["unavailable", "stale"])),
                    func.count().filter(Target.due_at.is_not(None)),
                ).where(
                    Target.project_id == self.project,
                    Target.changed_at >= sub.current_period_start,
                    # Keep the literal partial-index predicate usable with PostgreSQL generic plans.
                    text("(due_at IS NOT NULL OR quality IN ('unavailable','stale'))"),
                )
            )
        ).one()
        return dict(
            **kinds,
            total_events=total,
            reserved=reserved,
            cap=cap,
            uncapped=p.uncapped,
            remaining=None if cap is None else max(0, cap - total - reserved),
            warning=next((n for n in (100, 95, 80) if fraction * 100 >= n), None),
            today=today,
            share=total / estimate["organization_events"] if estimate["organization_events"] else 0,
            origins=origins,
            daily=[{"date": date, **daily[date]} for date in sorted(daily)],
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
            forecast=estimate,
            skipped=skipped,
            deferred=deferred,
            corrected=by_result.get("corrected", 0),
            failed=sum(
                v
                for k, v in by_result.items()
                if k not in ("published", "received", "corrected", "dispatched", "superseded")
            ),
            retried=retried,
        )

"""Transaction-local decision ledger. A provider attempt is never a unit of customer usage."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Date, delete, func, literal, select, text, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.billing.entities import Subscription
from app.core.miner.policy import State
from app.infrastructure.db.models import (
    DecisionUsageDayModel as Day,
    DecisionUsageModel as Usage,
    MinerMeterModel as Meter,
    MinerPolicyModel,
    ProjectModel,
    SubscriptionModel,
    UsageRecordModel as Record,
)
from app.registry.exceptions import ConflictError

# First-time admission accounts for almost all live traffic. The locked
# SELECT is a dependency of the insert, which in turn is the only source
# for the increment. This preserves meter-before-receipt order and rechecks
# the cap after a concurrent writer. Never create an empty meter here.
_ADMIT = (
    select(Meter)
    .from_statement(
        text("""
        WITH available AS (
          SELECT project_id, period_start FROM miner_meters
          WHERE project_id = :project AND period_start = :period
            AND (CAST(:cap AS bigint) IS NULL OR CAST(reserved AS bigint) + traces + sessions < :cap)
          FOR UPDATE
        ), admitted AS (
          INSERT INTO decision_eval_usage
            (scan_id, org_id, project_id, kind, source, origin, period_start, period_end,
             status, reservation, reserved_at, expires_at)
          SELECT :scan, :org, project_id, :kind, 'miner', :origin, period_start, :end_at,
                 'reserved', :lease, :now, :expires FROM available
          ON CONFLICT DO NOTHING
          RETURNING project_id, period_start
        )
        UPDATE miner_meters m SET reserved = m.reserved + 1
        FROM admitted a WHERE m.project_id = a.project_id AND m.period_start = a.period_start
        RETURNING m.*
    """)
    )
    .execution_options(populate_existing=True)
)


class DecisionLedger:
    """Lock a project period before mutating a reservation and its projected counters.

    The caller locks Miner admission first and revalidates the source generation.
    The period record is locked last so closing and settlement cannot pass each other.
    """

    def __init__(self, session: AsyncSession):
        self.db = session

    async def meter(self, project: UUID, period: datetime) -> Meter:
        """Obtain the constant-time budget projection for update."""
        statement = (
            select(Meter)
            .where(Meter.project_id == project, Meter.period_start == period)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = await self.db.scalar(statement)
        if not row:
            await self.db.execute(
                insert(Meter).values(project_id=project, period_start=period).on_conflict_do_nothing()
            )
            row = (await self.db.scalars(statement)).one()
            # A missing projection must never reset a paid project's cap.
            if await self.db.scalar(
                select(Usage.scan_id)
                .where(Usage.project_id == project, Usage.period_start == period, Usage.source == "miner")
                .limit(1)
            ):
                await self._populate(row)
        return row

    async def reserve(
        self,
        *,
        project: UUID,
        sub: SubscriptionModel,
        kind: str,
        origin: str,
        scan_id: str,
        lease: UUID,
        expires: datetime,
        cap: int | None,
        now: datetime,
    ) -> bool:
        """Reserve once across both kinds, even on a simultaneous last-slot race."""
        if not sub.current_period_start <= now < sub.current_period_end:
            return False
        admitted = await self.db.scalar(
            _ADMIT,
            {
                "project": project,
                "period": sub.current_period_start,
                "cap": cap,
                "scan": scan_id,
                "org": sub.org_id,
                "kind": kind,
                "origin": origin,
                "end_at": sub.current_period_end,
                "lease": lease,
                "now": now,
                "expires": min(expires, sub.current_period_end),
            },
        )
        if admitted is not None:
            return True
        # Missing projection, cap contention, retries and previously paid
        # corrections all require an authoritative reread under the same locks.
        meter = await self.meter(project, sub.current_period_start)
        row = await self.db.get(Usage, scan_id, with_for_update=True, populate_existing=True)
        if row and (
            row.project_id != project or row.org_id != sub.org_id or row.kind != kind or row.source != "miner"
        ):
            raise ConflictError("Invalid scan ownership.")
        if row and row.status == "settled":
            return True
        if row and row.status == "reserved":
            if row.reservation == lease:
                return True
            if row.expires_at > now or row.period_start != sub.current_period_start:
                return False
            meter.reserved -= 1
            self._release(row)
        if cap is not None and meter.reserved + meter.traces + meter.sessions >= cap:
            return False
        if not row:
            row = Usage(scan_id=scan_id, org_id=sub.org_id, project_id=project, kind=kind, source="miner")
            self.db.add(row)
        row.origin = origin
        row.period_start = sub.current_period_start
        row.period_end = sub.current_period_end
        row.status = "reserved"
        row.reservation = lease
        row.expires_at = min(expires, sub.current_period_end)
        row.reserved_at = now
        meter.reserved += 1
        await self.db.flush()
        return True

    @staticmethod
    def _release(row: Usage) -> None:
        row.status = "released"
        row.reservation = None
        row.expires_at = None

    async def revoke_org(self, org: UUID) -> None:
        """Release only uncharged Miner receipts after locking every project policy.

        No new authorization is possible under the caller's subscription and
        policy locks. Match the ordinary path's meter-before-usage order, even
        when a cleanup process is expiring the same leases. Keep settled
        receipts unchanged, including corrections already in progress.
        """
        projects = select(ProjectModel.id).where(ProjectModel.org_id == org)
        locked = await self.db.scalars(
            select(Meter)
            .where(Meter.project_id.in_(projects), Meter.reserved > 0)
            .order_by(Meter.project_id, Meter.period_start)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for meter in locked:
            meter.reserved = 0
        await self.db.flush()
        await self.db.execute(
            update(Usage)
            .where(Usage.org_id == org, Usage.source == "miner", Usage.status == "reserved")
            .values(status="released", reservation=None, expires_at=None)
        )

    async def release_deleted_project(self, project: UUID) -> None:
        """Free unpublishable holds after the project cascade, retaining settled usage and cost."""
        await self.db.execute(
            update(Usage)
            .where(
                Usage.project_id == project,
                Usage.source == "miner",
                Usage.status == "reserved",
                ~select(ProjectModel.id).where(ProjectModel.id == project).exists(),
            )
            .values(status="released", reservation=None, expires_at=None)
        )

    async def release(self, project: UUID, scan_id: str | None, lease: UUID | None) -> None:
        """Release only the lease that actually owns the authorization."""
        if scan_id is None or lease is None:
            return
        result = (
            await self.db.execute(
                select(Usage.period_start, select(ProjectModel.id).where(ProjectModel.id == project).exists()).where(
                    Usage.scan_id == scan_id,
                    Usage.project_id == project,
                    Usage.reservation == lease,
                    Usage.source == "miner",
                )
            )
        ).one_or_none()
        if result is None:
            return
        period, owned = result
        if not owned:
            # Direct database erasure can race a late provider response.
            # Recreating the deleted policy's meter would fail its FK.
            await self.release_deleted_project(project)
            return
        meter = await self.meter(project, period)
        row = await self.db.get(Usage, scan_id, with_for_update=True, populate_existing=True)
        if row and row.reservation == lease and row.project_id == project and row.status == "reserved":
            self._release(row)
            meter.reserved -= 1
            await self.db.flush()

    async def settle(self, project: UUID, sub: SubscriptionModel, scan_id: str, lease: UUID, now: datetime) -> bool:
        """Publish in the same transaction as the assessment. Corrections return False."""
        # Lock the meter before its receipt in the same trip. The scan can
        # be a correction to a settlement from a *previous* billing period.
        budget = aliased(
            Meter,
            select(Meter)
            .where(Meter.project_id == project, Meter.period_start == sub.current_period_start)
            .with_for_update()
            .cte("budget"),
        )
        pair = (
            await self.db.execute(
                select(budget, Usage)
                .select_from(budget)
                .join(Usage, Usage.project_id == budget.project_id)
                .where(Usage.scan_id == scan_id)
                .with_for_update(of=Usage)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if pair:
            meter, row = pair
        else:
            meter = await self.meter(project, sub.current_period_start)
            row = await self.db.get(Usage, scan_id, with_for_update=True, populate_existing=True)
        if not row or row.project_id != project or row.org_id != sub.org_id or row.source != "miner":
            raise ConflictError("Missing decision reservation.")
        if row.status == "settled":
            return False
        if (
            row.status != "reserved"
            or row.reservation != lease
            or row.expires_at <= now
            or row.period_start != sub.current_period_start
            or row.period_end != sub.current_period_end
        ):
            raise ConflictError("Expired or stale reservation.")
        column = Record.decision_trace_eval_count if row.kind == "trace" else Record.decision_session_eval_count
        settlement = (
            update(Record)
            .where(
                Record.org_id == row.org_id,
                Record.period_start == row.period_start,
                Record.period_end == row.period_end,
                Record.billed.is_(False),
            )
            .values({column: column + 1})
            .returning(Record.id)
            .cte("settlement")
        )
        # A closed period returns no rows, so the CTE cannot write a day
        # either. This is a projection of this one settlement, never another event.
        daily = insert(Day).from_select(
            ["project_id", "period_start", "day", "origin", "traces", "sessions"],
            select(
                literal(project),
                literal(row.period_start),
                literal(now.astimezone(UTC).date()),
                literal(row.origin),
                literal(int(row.kind == "trace")),
                literal(int(row.kind == "session")),
            ).select_from(settlement),
        )
        day = await self.db.scalar(
            daily.on_conflict_do_update(
                index_elements=[Day.project_id, Day.period_start, Day.day, Day.origin],
                set_={
                    "traces": Day.traces + daily.excluded.traces,
                    "sessions": Day.sessions + daily.excluded.sessions,
                },
            ).returning(Day.day)
        )
        if day is None:
            raise ConflictError("Cannot settle into a closed or missing usage period.")
        row.status = "settled"
        row.settled_at = now
        row.reservation = row.expires_at = None
        meter.reserved -= 1
        if row.kind == "trace":
            meter.traces += 1
        else:
            meter.sessions += 1
        await self.db.flush()
        return True

    async def balance(self, project: UUID, sub: SubscriptionModel | Subscription) -> tuple[int, int, int]:
        """Return project-only counts with a ledger fallback for a missing projection."""
        projected = (
            await self.db.execute(
                select(Meter.traces, Meter.sessions, Meter.reserved).where(
                    Meter.project_id == project, Meter.period_start == sub.current_period_start
                )
            )
        ).one_or_none()
        if projected:
            return tuple(projected)
        return tuple(
            (
                await self.db.execute(
                    select(
                        func.count().filter(Usage.status == "settled", Usage.kind == "trace"),
                        func.count().filter(Usage.status == "settled", Usage.kind == "session"),
                        func.count().filter(Usage.status == "reserved"),
                    ).where(
                        Usage.org_id == sub.org_id,
                        Usage.project_id == project,
                        Usage.source == "miner",
                        Usage.period_start == sub.current_period_start,
                    )
                )
            ).one()
        )

    @staticmethod
    def day_query(project: UUID, period: datetime):
        """Group in UTC regardless of the database session's timezone."""
        day = func.timezone("UTC", Usage.settled_at).cast(Date)
        return (
            select(
                day.label("day"),
                Usage.origin,
                func.count().filter(Usage.kind == "trace").label("traces"),
                func.count().filter(Usage.kind == "session").label("sessions"),
            )
            .where(
                Usage.project_id == project,
                Usage.period_start == period,
                Usage.source == "miner",
                Usage.status == "settled",
            )
            .group_by(day, Usage.origin)
            .order_by(day, Usage.origin)
        )

    async def organization_projects(
        self, org: UUID, period: datetime, expected: tuple[int, int]
    ) -> tuple[dict[UUID, str], dict[UUID, tuple[int, int]], tuple[int, int]]:
        """Use project meters when they balance and reconcile a racing or deleted project in one read.

        The organization period is incremented with each project settlement.
        When its counters and the meter query straddle a commit, read project
        and pooled counts in the same query. Only source=miner contributes
        to the Miner subtotal, even if other sources share the decision meter.
        """
        rows = await self.db.execute(
            select(ProjectModel.id, ProjectModel.name, Meter.traces, Meter.sessions)
            .outerjoin(Meter, (Meter.project_id == ProjectModel.id) & (Meter.period_start == period))
            .where(ProjectModel.org_id == org)
        )
        names: dict[UUID, str] = {}
        miner: dict[UUID, tuple[int, int]] = {}
        for project, name, traces, sessions in rows:
            names[project] = name
            miner[project] = traces or 0, sessions or 0
        if (sum(t for t, _ in miner.values()), sum(s for _, s in miner.values())) == expected:
            return names, miner, expected

        def count(kind: str, source: str | None = None):
            result = func.count().filter(Usage.kind == kind)
            return result.filter(Usage.source == source) if source else result

        ledger = await self.db.execute(
            select(
                Usage.project_id, count("trace", "miner"), count("session", "miner"), count("trace"), count("session")
            )
            .where(Usage.org_id == org, Usage.period_start == period, Usage.status == "settled")
            .group_by(Usage.project_id)
        )
        miner = {}
        a = b = 0
        for project, traces, sessions, all_traces, all_sessions in ledger:
            miner[project] = traces, sessions
            a += all_traces
            b += all_sessions
        return names, miner, (a, b)

    async def days(self, project: UUID, sub: SubscriptionModel | Subscription, traces: int, sessions: int) -> list:
        """Use the smaller projection only when it covers the full period balance."""
        period = sub.current_period_start
        rows = (
            await self.db.execute(
                select(Day.day, Day.origin, Day.traces, Day.sessions)
                .where(Day.project_id == project, Day.period_start == period)
                .order_by(Day.day, Day.origin)
            )
        ).all()
        if (sum(r.traces for r in rows), sum(r.sessions for r in rows)) != (traces, sessions):
            rows = (await self.db.execute(self.day_query(project, period).where(Usage.org_id == sub.org_id))).all()
        return list(rows)

    async def rebuild_meter(self, project: UUID, period: datetime) -> None:
        """Repair this project's meter and daily breakdown without touching the invoice."""
        meter = await self.meter(project, period)
        await self._populate(meter)

    async def _populate(self, meter: Meter) -> None:
        project, period = meter.project_id, meter.period_start
        rows = (await self.db.execute(self.day_query(project, period))).all()
        meter.traces = sum(r.traces for r in rows)
        meter.sessions = sum(r.sessions for r in rows)
        meter.reserved = await self.db.scalar(
            select(func.count())
            .select_from(Usage)
            .where(
                Usage.project_id == project,
                Usage.period_start == period,
                Usage.source == "miner",
                Usage.status == "reserved",
            )
        )
        await self.db.execute(delete(Day).where(Day.project_id == project, Day.period_start == period))
        if rows:
            await self.db.execute(
                insert(Day), [dict(project_id=project, period_start=period, **r._mapping) for r in rows]
            )
        meter.reconciled_at = datetime.now(UTC)
        await self.db.flush()

    async def reconcile(self, org: UUID, period: datetime) -> tuple[int, int]:
        """Compare both sources in one MVCC snapshot. Serialize only actual repairs."""
        totals = select(
            func.count().filter(Usage.kind == "trace").label("traces"),
            func.count().filter(Usage.kind == "session").label("sessions"),
        ).where(Usage.org_id == org, Usage.period_start == period, Usage.status == "settled")
        ledger = totals.subquery()
        record = select(Record).where(Record.org_id == org, Record.period_start == period)
        projection = (
            await self.db.execute(
                record.with_only_columns(
                    Record.decision_trace_eval_count,
                    Record.decision_session_eval_count,
                    ledger.c.traces,
                    ledger.c.sessions,
                )
                .select_from(Record)
                .join(ledger, true())
            )
        ).one_or_none()
        if projection is None:
            return 0, 0
        traces, sessions, a, b = projection
        if (traces, sessions) == (a, b):
            return a, b

        # Another worker might have published while the aggregate was being
        # read. Recount after acquiring its lock, never write the previous view.
        locked = await self.db.scalar(record.with_for_update().execution_options(populate_existing=True))
        if not locked:
            raise ConflictError("Decision usage period is missing.")
        a, b = (await self.db.execute(totals)).one()
        if (locked.decision_trace_eval_count, locked.decision_session_eval_count) != (a, b):
            if locked.billed:
                raise ConflictError("Closed decision period requires reconciliation.")
            locked.decision_trace_eval_count = a
            locked.decision_session_eval_count = b
            await self.db.flush()
        return a, b

    async def expire(
        self, now: datetime, limit: int = 256, org: UUID | None = None, period: datetime | None = None
    ) -> int:
        """Sweep expired reservations including erased targets, without reusing a prior lease."""
        stmt = select(Usage.project_id, Usage.period_start, Usage.scan_id, Usage.reservation).where(
            Usage.status == "reserved", Usage.source == "miner", Usage.expires_at <= now
        )
        if org:
            stmt = stmt.where(Usage.org_id == org, Usage.period_start == period)
        rows = (
            await self.db.execute(stmt.order_by(Usage.project_id, Usage.period_start, Usage.scan_id).limit(limit))
        ).all()
        if not rows:
            return 0
        # A sweeper has no policy lock. Fence project deletion first and
        # retain meter-before-receipt order across all competing publishers.
        # An already erased project has no meter, but its holds still expire.
        owners = set(
            await self.db.scalars(
                select(ProjectModel.id)
                .where(ProjectModel.id.in_({row.project_id for row in rows}))
                .order_by(ProjectModel.id)
                .with_for_update(read=True, key_share=True)
            )
        )
        periods = sorted({(r.project_id, r.period_start) for r in rows if r.project_id in owners})
        meters = {key: await self.meter(*key) for key in periods}
        # A concurrent retry may have taken over the same scan. Deduct
        # only leases this statement actually released, once per period.
        released = await self.db.execute(
            update(Usage)
            .where(
                Usage.source == "miner",
                Usage.status == "reserved",
                Usage.expires_at <= now,
                tuple_(Usage.scan_id, Usage.reservation).in_([(r.scan_id, r.reservation) for r in rows]),
            )
            .values(status="released", reservation=None, expires_at=None)
            .returning(Usage.project_id, Usage.period_start)
            .execution_options(synchronize_session="fetch")
        )
        counts = Counter(released.tuples())
        for key, count in counts.items():
            if key in meters:
                meters[key].reserved -= count
        await self.db.flush()
        return counts.total()

    async def amend_period(self, sub: Subscription, end: datetime, *, reset: bool) -> None:
        """Align outstanding authorizations and project caps with a verified period change."""
        projects = select(ProjectModel.id).where(ProjectModel.org_id == sub.org_id)
        await self.db.execute(
            update(MinerPolicyModel)
            .where(
                MinerPolicyModel.project_id.in_(projects),
                MinerPolicyModel.state == State.LIMITED,
                MinerPolicyModel.reason == "project_cap",
                MinerPolicyModel.retry_at == sub.current_period_end,
            )
            .values(retry_at=end)
        )
        if reset:
            # All leases were bounded by the original end. A reset supersedes
            # those authorizations now. Reuse the normal meter-first release.
            await self.check_close(sub.org_id, sub.current_period_start, superseded_end=sub.current_period_end)
            return
        # A scheduled cancellation leaves the same budget open. Never extend
        # a worker's lease or rewrite the terms of an already settled scan.
        await self.db.execute(
            update(Usage)
            .where(
                Usage.org_id == sub.org_id,
                Usage.period_start == sub.current_period_start,
                Usage.period_end == sub.current_period_end,
                Usage.status == "reserved",
            )
            .values(period_end=end, expires_at=func.least(Usage.expires_at, end))
        )

    async def check_close(self, org: UUID, period: datetime, *, superseded_end: datetime | None = None) -> None:
        """Refuse to finalize a period with unresolved authorized scans."""
        # Inference holds a SHARE lock on this row only during admission
        # and publication. Wait out their commits, then keep later writers
        # out until this transaction has staged the final usage snapshot.
        await self.db.execute(
            select(SubscriptionModel.id).where(SubscriptionModel.org_id == org).with_for_update(key_share=True)
        )
        cutoff = superseded_end or datetime.now(UTC)
        # All pages belong to the closing transaction. Rolling back after
        # page one would indefinitely block an invoice with >256 old holds.
        while await self.expire(cutoff, org=org, period=period):
            pass
        if await self.db.scalar(
            select(Usage.scan_id)
            .where(Usage.org_id == org, Usage.period_start == period, Usage.status == "reserved")
            .limit(1)
        ):
            raise ConflictError("Awaiting outstanding decision scans. Retry period close.")

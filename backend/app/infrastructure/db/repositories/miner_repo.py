"""Scoped Miner control plane, snapshot invalidations and subscription checks."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import Select, Update, case, func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.billing.plans import plan_pricing
from app.core.evals.metrics.system_one.metric import canonical
from app.core.miner.policy import State, entitled
from app.infrastructure.db.models import (
    BillingReportModel as Report,
    MembershipModel,
    MinerBackfillModel as Backfill,
    MinerChangeModel as Change,
    MinerErasureModel as Erasure,
    MinerIssueModel as Issue,
    MinerOperationModel as Operation,
    MinerPolicyModel as Miner,
    MinerRollupModel as Rollup,
    MinerTargetModel as Target,
    ProjectModel,
    SubscriptionModel as Subscription,
    TraceModel as Trace,
    UsageRecordModel as Record,
)
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.registry.constants import MembershipRole
from app.registry.exceptions import AuthorizationError, ConflictError
from app.registry.settings import settings


# Disjoint ingestion (0–15), erasure (16), and publication (17–32) clocks
# prevent a publisher from queueing trace commits or inverting their row locks.
ERASURE_SHARD = 16


def erased_source():
    """Apply the same temporary delivery fence as atomic capture to projected trace reads."""
    key = func.encode(func.sha256(func.uuid_send(Trace.project_id).op("||")(func.uuid_send(Trace.trace_id))), "hex")
    return (
        select(Erasure.source_hash)
        .where(
            Erasure.project_id == Trace.project_id,
            Erasure.source_hash == key,
            Erasure.expires_at > func.now(),
        )
        .correlate(Trace)
        .exists()
    )


# One publication dirties a bounded set of hours and advances one clock.
# Consume the RETURNING stream (including when a bucket was already dirty)
# before the clock upsert, maintaining the same lock order as ingestion.
_DIRTY_HOURS = text("""
    WITH dirty AS (
        INSERT INTO miner_rollups (project_id, kind, bucket, counts, dirty)
        SELECT :project, :kind, bucket, '{}'::jsonb, true
        FROM unnest(CAST(:buckets AS timestamptz[])) AS hours(bucket) ORDER BY bucket
        ON CONFLICT (project_id, kind, bucket)
            DO UPDATE SET dirty = true WHERE NOT miner_rollups.dirty
        RETURNING bucket
    )
    INSERT INTO miner_changes (project_id, shard, version, changed_at)
    SELECT :project, :shard, 1, now() FROM (SELECT count(*) FROM dirty) AS completed
    ON CONFLICT (project_id, shard)
        DO UPDATE SET version = miner_changes.version + 1, changed_at = now()
""")


async def invalidate(
    db: AsyncSession,
    project: UUID,
    shard: int = 0,
    *,
    kind: str | None = None,
    source_at: datetime | None = None,
    previous_at: datetime | None = None,
    erasure: bool = False,
) -> None:
    """Expire snapshots atomically with their source, including out-of-order commits."""
    key = ERASURE_SHARD if erasure else ERASURE_SHARD + 1 + shard % ERASURE_SHARD
    if kind and source_at:
        # A new session endpoint can change the source hour. Take both
        # bucket locks in the same order as atomic ingestion.
        buckets = {
            t.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            for t in (source_at, previous_at)
            if t is not None
        }
        await db.flush()
        await db.execute(_DIRTY_HOURS, {"project": project, "kind": kind, "buckets": sorted(buckets), "shard": key})
        return
    stmt = insert(Change).values(project_id=project, shard=key)
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["project_id", "shard"], set_={"version": Change.version + 1, "changed_at": func.now()}
        )
    )


def _subscription(project: UUID):
    price = (
        select(Report.pricing)
        .where(Report.usage_record_id == Record.id)
        .order_by(Report.created_at, Report.id)
        .limit(1)
        .correlate(Record)
        .scalar_subquery()
    )
    return (
        select(Subscription, price, Record.billed)
        .join(ProjectModel, ProjectModel.org_id == Subscription.org_id)
        .outerjoin(
            Record, (Record.org_id == Subscription.org_id) & (Record.period_start == Subscription.current_period_start)
        )
        .where(ProjectModel.id == project)
        .execution_options(populate_existing=True)
    )


def _entitled_pricing(sub: Subscription, pricing: dict | None) -> dict:
    pricing = pricing or plan_pricing(sub.plan)
    if not entitled(sub.plan, sub.status, local=settings.local_development, pooled="included_events" in pricing):
        raise AuthorizationError(
            "Miner requires an active Startup or Enterprise shared-event subscription or local Development."
        )
    return pricing


class PeriodTransition(ConflictError):
    """Current billing terms cannot authorize new work until the period is reconciled."""


async def subscription(db: AsyncSession, project: UUID, *, lock: bool = False) -> tuple[Subscription, dict]:
    """Resolve ownership, effective price snapshot and status on every access. No Redis entitlement cache."""
    if lock and settings.local_development:
        org = select(ProjectModel.org_id).where(ProjectModel.id == project).scalar_subquery()
        await BillingRepository(db).ensure_development_period(org)
    stmt = _subscription(project)
    if lock:
        # Serialize admission and publication against project deletion
        # before acquiring the policy, target, meter or receipt locks.
        stmt = stmt.with_for_update(read=True, of=[Subscription, ProjectModel])
    row = (await db.execute(stmt)).one_or_none()
    if not row:
        raise AuthorizationError("A subscription is required.")
    sub, pricing, billed = row
    pricing = _entitled_pricing(sub, pricing)
    if lock and (billed or not sub.current_period_start <= datetime.now(UTC) < sub.current_period_end):
        raise PeriodTransition("Waiting for billing period reconciliation.")
    return sub, pricing


async def verify_access(
    db: AsyncSession,
    project: UUID,
    org: UUID,
    actor: UUID,
    *,
    version: int | None = None,
    erasure: int | None = None,
    write: bool = False,
) -> MembershipRole:
    """Check current membership, ownership, plan and freshness in a single committed view.

    Serialize commands against role changes, project deletion and plan transitions.
    Reads stay lock free and recheck once the response has been assembled, including
    cache hits and conditional requests. A busy viewport tolerates new observations
    but never deletion. Ordinary readers require their entire generation to match.
    """
    stmt = (
        _subscription(project)
        .join(MembershipModel, MembershipModel.org_id == ProjectModel.org_id)
        .where(ProjectModel.org_id == org, MembershipModel.user_id == actor)
        .add_columns(MembershipModel.role)
    )
    if write:
        # Renew before the shared command fence, never by upgrading it
        # concurrently with another administrator.
        if settings.local_development:
            await BillingRepository(db).ensure_development_period(org)
        stmt = stmt.with_for_update(read=True, of=[Subscription, ProjectModel, MembershipModel])
    expected = version if version is not None else erasure
    if expected is not None:
        clock = select(func.coalesce(func.sum(Change.version), 0)).where(Change.project_id == project)
        if version is None:
            clock = clock.where(Change.shard == ERASURE_SHARD)
        stmt = stmt.add_columns(clock.scalar_subquery())
    row = (await db.execute(stmt)).one_or_none()
    if not row:
        raise AuthorizationError("Miner access is no longer available.")
    _entitled_pricing(row[0], row[1])
    if expected is not None and row[4] != expected:
        raise ConflictError("Miner view has changed. Refresh the snapshot.")
    return row[3]


async def invalidate_hours(db: AsyncSession, affected: Select) -> None:
    """Mark exactly the changed UTC hours, including an in-progress repair.

    The caller owns an exclusive policy lock. Cold hours already take the
    authoritative read path, and dirty hours already await a rebuild.
    """
    await db.execute(
        update(Rollup)
        .where(
            Rollup.dirty.is_(False),
            tuple_(Rollup.project_id, Rollup.kind, Rollup.bucket).in_(affected),
        )
        .values(dirty=True)
        .execution_options(synchronize_session=False)
    )


async def update_queued(db: AsyncSession, change: Update) -> None:
    """Apply a bulk control command without fetching individual targets into Python."""
    affected = change.returning(
        Target.project_id, Target.kind, func.date_trunc("hour", Target.source_at, "UTC").label("bucket")
    ).cte("changed_targets")
    await invalidate_hours(db, select(affected.c.project_id, affected.c.kind, affected.c.bucket).distinct())


async def release_assignments(db: AsyncSession, org: UUID, membership: UUID) -> None:
    """Clear current issue owners in the same transaction as membership removal.

    The caller already holds the membership lock. Serialize with reviews
    in project order and expire each affected project's snapshot once.
    Keep the opaque historical reference in the immutable audit entry.
    """
    owners = select(Issue.project_id).where(Issue.assignee_membership_id == membership)
    projects = list(
        await db.scalars(
            select(Miner.project_id)
            .join(ProjectModel, ProjectModel.id == Miner.project_id)
            .where(ProjectModel.org_id == org, Miner.project_id.in_(owners))
            .order_by(Miner.project_id)
            .with_for_update(of=Miner, key_share=True)
        )
    )
    if not projects:
        return
    await db.execute(
        update(Issue)
        .where(Issue.project_id.in_(projects), Issue.assignee_membership_id == membership)
        .values(assignee_membership_id=None, revision=Issue.revision + 1)
    )
    for project in projects:
        await invalidate(db, project)


async def suspend_org(db: AsyncSession, org: UUID) -> None:
    """Fence dispatch synchronously on lost access. Reactivation always requires a human."""
    projects = select(ProjectModel.id).where(ProjectModel.org_id == org)
    # A non-key UPDATE is compatible with capture's KEY SHARE lock.
    # Wait for concurrent writes before taking the snapshot of pending
    # targets, in the same order as other multi-project control commands.
    await db.execute(
        select(Miner.project_id).where(Miner.project_id.in_(projects)).order_by(Miner.project_id).with_for_update()
    )
    now = datetime.now(UTC)
    await db.execute(
        update(Miner)
        .where(Miner.project_id.in_(projects), Miner.state != State.DISABLED)
        .values(
            state=State.PAUSED, drain_to=None, reason="entitlement_revoked", gap_start=now, version=Miner.version + 1
        )
    )
    await update_queued(
        db,
        update(Target)
        .where(Target.project_id.in_(projects), Target.due_at.is_not(None))
        .values(
            due_at=None,
            lease=None,
            expires_at=None,
            authorized_at=None,
            reason="entitlement_revoked",
            quality="stale",
            current_id=None,
            primary_issue=None,
            eligible_mask=0,
            failed_mask=0,
            local_evidence=None,
            generation=Target.generation + 1,
        ),
    )
    await db.execute(
        update(Backfill)
        .where(Backfill.project_id.in_(projects), Backfill.status.in_(["active", "queued"]))
        .values(status="cancelled")
    )
    await DecisionLedger(db).revoke_org(org)
    await db.execute(
        update(Change).where(Change.project_id.in_(projects)).values(version=Change.version + 1, changed_at=now)
    )


# Temporary throttling belongs to queued work. Keep the durable policy
# runnable so a short-lived capacity limit refills automatically.
DEFERRED = (
    "provider_rate",
    "organization_rate",
    "project_rate",
    "provider_circuit",
    "bundle_circuit",
    "permit_in_use",
    "dispatch_delayed",
    "rate_control_unavailable",
    "rate_limit",
    "provider_unavailable",
    "timeout",
    "awaiting budget",
    "awaiting billing period",
)


async def complete_drain(db: AsyncSession, miner: Miner) -> None:
    """Advance a serialized drain when its last authorized target completes or disappears."""
    if miner.state != State.DRAINING:
        return
    if not await db.scalar(
        select(Target.id)
        .where(Target.project_id == miner.project_id, Target.lease.is_not(None), Target.authorized_at.is_not(None))
        .limit(1)
    ):
        miner.state = miner.drain_to or State.PAUSED
        miner.drain_to = None
        miner.version += 1


class MinerRepository:
    """All operations are bound to one authenticated project."""

    def __init__(self, db: AsyncSession, project: UUID):
        self.db = db
        self.project = project

    async def policy(self, *, lock: bool = False, create: bool = False) -> Miner | None:
        """Serialize first activation and subsequent state transitions."""
        if create:
            await self.db.execute(insert(Miner).values(project_id=self.project).on_conflict_do_nothing())
        return await self.db.get(Miner, self.project, with_for_update=lock, populate_existing=True)

    async def receipt(self, key: str, actor: UUID, action: str, body: dict) -> tuple[str, dict | None]:
        """Require exact command replay, including actor and project."""
        fp = sha256(canonical([str(actor), action, body]).encode()).hexdigest()
        record = await self.db.get(Operation, (self.project, key))
        if record and record.fingerprint != fp:
            raise ConflictError("Idempotency key already used by a different command.")
        return fp, record.response if record else None

    async def record(
        self, key: str, actor: UUID, action: str, fp: str, revision: int, attrs: dict, response: dict
    ) -> None:
        """Save an immutable, content-free audit receipt inside the mutation transaction."""
        self.db.add(
            Operation(
                project_id=self.project,
                key=key,
                actor_id=actor,
                action=action,
                fingerprint=fp,
                revision=revision,
                attributes=attrs,
                response=response,
            )
        )
        await invalidate(self.db, self.project)

    async def pending(self) -> int:
        """Count authorizations that are still able to settle."""
        return await self.db.scalar(
            select(func.count())
            .select_from(Target)
            .where(
                Target.project_id == self.project,
                Target.lease.is_not(None),
                Target.authorized_at.is_not(None),
                Target.expires_at > func.now(),
            )
        )

    async def deferred(self, *, capped: bool) -> tuple[int, str | None, datetime | None, datetime | None]:
        """Report waiting work separately from ordinary quiet periods and active calls."""
        query = (
            select(
                Target.reason,
                func.count(),
                func.min(Target.due_at),
                func.min(func.coalesce(Target.first_dirty, Target.changed_at)),
            )
            .where(Target.project_id == self.project, Target.lease.is_(None), Target.due_at.is_not(None))
            .group_by(Target.reason)
            .order_by(func.min(Target.due_at), Target.reason)
        )
        if not capped:
            query = query.where(Target.reason.in_(DEFERRED))
        rows = (await self.db.execute(query)).all()
        if not rows:
            return 0, None, None, None
        return sum(row[1] for row in rows), rows[0][0], rows[0][2], min(row[3] for row in rows)

    async def abandon(self) -> None:
        """Close admission immediately without undoing previously authorized charges."""
        await update_queued(
            self.db,
            update(Target)
            .where(Target.project_id == self.project, Target.authorized_at.is_(None), Target.due_at.is_not(None))
            .values(
                due_at=None,
                lease=None,
                expires_at=None,
                quality=case((Target.current_id.is_not(None), Target.quality), else_="unavailable"),
                reason=case((Target.current_id.is_not(None), Target.reason), else_="admission closed"),
                first_dirty=None,
                backfill_id=None,
                origin="live",
            ),
        )
        await self.db.execute(
            update(Backfill)
            .where(Backfill.project_id == self.project, Backfill.status.in_(["active", "queued"]))
            .values(status="cancelled")
        )

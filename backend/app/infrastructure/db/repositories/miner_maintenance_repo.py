"""Bounded reconciliation, catch-up dispatch, expiry and daily rollup repair."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, literal, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, load_only

from app.core.miner.policy import Policy, State
from app.infrastructure.db.models import (
    MinerBackfillModel as Backfill,
    MinerErasureModel as Erasure,
    MinerMeterModel as Meter,
    MinerPolicyModel as Miner,
    MinerRollupModel as Rollup,
    MinerTargetModel as Target,
    TraceModel as Trace,
)
from app.infrastructure.db.repositories import miner_facets_repo, miner_inbox_repo, miner_rollups_repo
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_repo import MinerRepository, erased_source, invalidate, subscription
from app.registry.exceptions import AuthorizationError, ConflictError


def scope_filters(policy: Policy) -> list:
    """Apply cheap, indexable metadata restrictions before any projected text read."""
    filters = [
        Trace.status.in_(["COMPLETED", "ERROR"]),
        ~Trace.tags.overlap(["pandaprobe:internal", "pandaprobe:private", *policy.excluded_tags]),
        or_(~Trace.metadata_.has_key("miner.exclude"), Trace.metadata_["miner.exclude"].astext == "false"),
        func.coalesce(Trace.metadata_["pandaprobe.origin"].astext, "").notin_(
            ["evaluation", "investigation", "maintenance", "internal"]
        ),
        func.coalesce(Trace.metadata_["pandaprobe.reflect"]["role"].astext, "task") == "task",
    ]
    if policy.environments:
        filters.append(Trace.environment.in_(policy.environments))
    if policy.tags:
        filters.append(Trace.tags.contains(list(policy.tags)))
    return filters


def trusted_close(policy: Policy, *, live: bool):
    """Use task order for closure even though the history cursor follows ingestion order."""
    if not policy.trust_session_close:
        return literal(False)
    member = aliased(Trace)

    def explicit(row):
        return and_(
            row.status.in_(["COMPLETED", "ERROR"]),
            row.metadata_["miner.session_closed"].astext == "true",
            func.jsonb_typeof(row.metadata_["miner.session_closed"]) == "boolean",
        )

    siblings = [member.project_id == Trace.project_id, member.session_id == Trace.session_id]
    if live:
        # Simulate the close that would have been observed on this arrival.
        return and_(
            explicit(Trace),
            ~select(member.trace_id)
            .where(
                *siblings,
                tuple_(member.started_at, member.trace_id) > tuple_(Trace.started_at, Trace.trace_id),
                tuple_(member.created_at, member.trace_id) <= tuple_(Trace.created_at, Trace.trace_id),
            )
            .correlate(Trace)
            .exists(),
        )
    return (
        select(explicit(member))
        .where(*siblings)
        .order_by(member.started_at.desc(), member.trace_id.desc())
        .limit(1)
        .correlate(Trace)
        .scalar_subquery()
    )


async def dispatch_history(db: AsyncSession, limit: int = 128) -> int:
    """Walk a stable high-water cursor. Live jobs win conflicts, duplicate scopes never stack."""
    if limit < 1:
        return 0
    # One candidate per project. Waiting for a billing period must not
    # prevent another project's approved history.
    priority = (Backfill.enqueued, Backfill.created_at, Backfill.id)
    pending = (
        select(
            Backfill.project_id,
            Backfill.id,
            Backfill.enqueued,
            Backfill.created_at,
            func.row_number().over(partition_by=Backfill.project_id, order_by=priority).label("turn"),
        )
        .join(Miner, Miner.project_id == Backfill.project_id)
        .where(
            Backfill.status == "active", Miner.state == State.RUNNING, Backfill.policy_version == Miner.policy_version
        )
    )
    q = pending.subquery().c
    candidates = await db.execute(
        select(q.project_id, q.id).where(q.turn == 1).order_by(q.enqueued, q.created_at, q.id).limit(32)
    )
    for project, job_id in candidates:
        try:
            await subscription(db, project, lock=True)
        except (ConflictError, AuthorizationError):
            continue
        miner = await db.get(
            Miner, project, with_for_update={"key_share": True, "skip_locked": True}, populate_existing=True
        )
        if not miner or miner.state != State.RUNNING:
            continue
        job = await db.get(Backfill, (project, job_id), with_for_update=True, populate_existing=True)
        if job and job.status == "active" and job.policy_version == miner.policy_version:
            break
    else:
        return 0
    policy = Policy.model_validate(miner.policy)
    stmt = select(
        Trace.trace_id,
        Trace.created_at,
        Trace.started_at,
        Trace.name,
        Trace.environment,
        Trace.release,
        Trace.session_id,
    ).where(
        Trace.project_id == project,
        Trace.created_at >= job.start,
        Trace.created_at < job.end,
        *scope_filters(policy),
        ~erased_source(),
    )
    if job.kind == "session":
        # A history scan buys a settled snapshot, never one scan per turn.
        member = aliased(Trace)
        stmt = stmt.where(
            Trace.session_id.is_not(None),
            Trace.session_id != "",
            ~select(member.trace_id)
            .where(
                member.project_id == project,
                member.session_id == Trace.session_id,
                tuple_(member.created_at, member.trace_id) > tuple_(Trace.created_at, Trace.trace_id),
            )
            .exists(),
            or_(
                trusted_close(policy, live=False),
                Trace.created_at <= func.now() - timedelta(seconds=policy.session_quiet_seconds),
            ),
        )
    if job.cursor_time:
        stmt = stmt.where(tuple_(Trace.created_at, Trace.trace_id) > (job.cursor_time, job.cursor_id))
    rows = (await db.execute(stmt.order_by(Trace.created_at, Trace.trace_id).limit(limit))).all()
    now = datetime.now(UTC)
    values = {}
    for row in rows:
        job.cursor_time, job.cursor_id = row.created_at, row.trace_id
        trace = job.kind == "trace"
        identity = row.trace_id if trace else row.session_id
        values[identity] = dict(
            project_id=project,
            kind=job.kind,
            trace_id=row.trace_id if trace else None,
            session_id=row.session_id,
            conversation_id=None if trace else row.session_id,
            source_at=row.started_at,
            # For a new history row, inactivity starts at the last arrival.
            # On conflict retain the recorded timestamp of more recent edits.
            changed_at=row.created_at,
            workflow=row.name,
            environment=row.environment,
            release=row.release,
            origin=job.origin,
            backfill_id=job.id,
            policy_version=miner.policy_version,
            first_dirty=now,
            due_at=now,
            intent="initial",
            x=3000 + row.trace_id.int % 59000,
            y=62500,
        )
        if len(values) >= job.event_limit - job.enqueued:
            break
    inserted = 0
    if values:
        stmt = insert(Target).values(list(values.values()))
        # Successful identical history is already covered. Fresh analysis explicitly changes intent.
        # A history command alone changes neither source generation nor the last
        # successful billing identity. Switch intent only on publication.
        update_values = dict(origin=job.origin, backfill_id=job.id, first_dirty=now, due_at=now, attempts=0)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_miner_trace" if job.kind == "trace" else "uq_miner_conversation",
            set_=update_values,
            where=and_(
                Target.lease.is_(None),
                Target.due_at.is_(None),
                Target.backfill_id.is_(None),
                Target.intent != str(job.id),
                or_(job.fresh, Target.current_id.is_(None), Target.policy_version != miner.policy_version),
            ),
        )
        affected = list(await db.scalars(stmt.returning(Target.source_at)))
        inserted = len(affected)
        if affected:
            buckets = sorted({when.astimezone(UTC).replace(minute=0, second=0, microsecond=0) for when in affected})
            upsert = insert(Rollup).values(
                [dict(project_id=project, kind=job.kind, bucket=b, dirty=True) for b in buckets]
            )
            await db.execute(
                upsert.on_conflict_do_update(index_elements=["project_id", "kind", "bucket"], set_={"dirty": True})
            )
        # The approved limit bounds the deterministic prefix of targets. Count
        # already covered or concurrently claimed members as finished without
        # reaching farther into history and surprising a repeated request.
        job.enqueued += len(values)
        job.completed += len(values) - inserted
        await invalidate(db, project)
    exhausted = not rows or (len(rows) < limit and job.cursor_id == rows[-1].trace_id)
    if exhausted or job.enqueued >= job.event_limit:
        job.status = "complete" if job.enqueued == job.completed else "queued"
    return inserted


async def repair_rollups(sessions: async_sessionmaker[AsyncSession], limit: int = 32) -> int:
    """Reserve invalid hours briefly, then compute without blocking ingestion.

    A reservation is neither clean (wrong format) nor dirty. The very first
    concurrent source change marks it dirty again, fencing off the computed
    result. Abandoned reservations become eligible again after two minutes.
    """
    token = str(uuid4())
    now = datetime.now(UTC)
    claims: dict[tuple[UUID, str], list[datetime]] = {}
    async with sessions.begin() as db:
        rows = list(
            await db.scalars(
                select(Rollup)
                .options(load_only(Rollup.project_id, Rollup.kind, Rollup.bucket))
                .where(
                    or_(
                        Rollup.dirty,
                        and_(
                            Rollup.format_version < miner_rollups_repo.FORMAT,
                            or_(Rollup.repair_after.is_(None), Rollup.repair_after <= now),
                        ),
                    )
                )
                .order_by(Rollup.bucket, Rollup.project_id, Rollup.kind)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        for row in rows:
            claims.setdefault((row.project_id, row.kind), []).append(row.bucket)
            row.dirty = False
            row.format_version = 0
            row.repair_after = now + timedelta(minutes=2)
            row.counts = {"v": 0, "token": token, "until": int(row.repair_after.timestamp())}
    for (project, kind), buckets in claims.items():
        where = [
            Target.project_id == project,
            Target.kind == kind,
            miner_rollups_repo.ranges([(b, b + miner_rollups_repo.HOUR) for b in buckets]),
        ]
        async with sessions() as db:
            data = await miner_rollups_repo.summarize(db, where)
            await miner_inbox_repo.materialize(db, where, data)
            await miner_facets_repo.materialize(db, where, data)

        async with sessions.begin() as db:
            current = await db.scalars(
                select(Rollup)
                .where(
                    Rollup.project_id == project,
                    Rollup.kind == kind,
                    Rollup.bucket.in_(buckets),
                    Rollup.dirty.is_(False),
                    Rollup.counts["token"].astext == token,
                )
                .order_by(Rollup.bucket)
                .with_for_update(skip_locked=True)
            )
            for row in current:
                # Never reuse a previous closed-hour map after a late edit,
                # even if its overview totals happen to be identical.
                row.counts = {**data.get(row.bucket, miner_rollups_repo.empty()), "publication": token}
                row.repair_after = None
                row.format_version = miner_rollups_repo.FORMAT
    return len(rows)


async def reset_limits(db: AsyncSession, limit: int = 32) -> None:
    """Restart prospective capture after the authorized billing period changes, never bill a hidden backlog."""
    now = datetime.now(UTC)
    projects = list(
        await db.scalars(
            select(Miner.project_id).where(Miner.state == State.LIMITED, Miner.retry_at <= now).limit(limit)
        )
    )
    for project in projects:
        try:
            sub, pricing = await subscription(db, project, lock=True)
        except (AuthorizationError, ConflictError):
            continue
        repo = MinerRepository(db, project)
        miner = await repo.policy(lock=True)
        if not miner or miner.state != State.LIMITED or miner.retry_at > now or await repo.pending():
            continue
        if miner.reason == "project_cap":
            if sub.current_period_start < miner.retry_at:
                continue
            await repo.abandon()
            miner.since = now
        miner.state = State.RUNNING
        miner.reason = miner.retry_at = None
        miner.version += 1
        await invalidate(db, project)
    await db.execute(
        delete(Erasure).where(
            tuple_(Erasure.project_id, Erasure.source_hash).in_(
                select(Erasure.project_id, Erasure.source_hash).where(Erasure.expires_at <= now).limit(500)
            )
        )
    )
    # Surviving history jobs can lose their final pending target to a hard deletion.
    await db.execute(
        update(Backfill)
        .where(
            Backfill.status == "queued",
            ~select(Target.id)
            .where(Target.project_id == Backfill.project_id, Target.backfill_id == Backfill.id)
            .exists(),
        )
        .values(status="complete")
    )


async def reconcile_meters(db: AsyncSession, limit: int = 4) -> int:
    """Compare balances and days in one MVCC snapshot, without locking healthy projects during scans.

    Only a discrepancy takes the settlement lock and re-reads the ledger.
    Rotate projects even if the same busy period always has fresh activity.
    """
    checked = (
        await db.execute(
            text("""
        WITH candidates AS MATERIALIZED (
            SELECT project_id,period_start,reserved,traces,sessions FROM miner_meters
            WHERE period_start>now()-interval '40 days'
            ORDER BY reconciled_at NULLS FIRST, period_start DESC, project_id LIMIT :limit
        ), ledger AS MATERIALIZED (
            SELECT project_id, period_start, (settled_at AT TIME ZONE 'UTC')::date AS day, origin,
                   count(*) FILTER(WHERE status='reserved') AS reserved,
                   count(*) FILTER(WHERE status='settled' AND kind='trace') AS traces,
                   count(*) FILTER(WHERE status='settled' AND kind='session') AS sessions
            FROM decision_eval_usage JOIN candidates USING(project_id, period_start)
            WHERE source='miner' AND status IN ('reserved','settled')
            GROUP BY 1,2,3,4
        ), days AS (
            SELECT d.* FROM decision_usage_days d JOIN candidates USING(project_id,period_start)
        ), drift AS (
            SELECT project_id,period_start
            FROM (SELECT * FROM ledger WHERE day IS NOT NULL) l
            FULL JOIN days d USING(project_id,period_start,day,origin)
            WHERE (l.traces,l.sessions) IS DISTINCT FROM (d.traces,d.sessions)
        )
        SELECT c.project_id,c.period_start,
            (c.reserved,c.traces,c.sessions) IS DISTINCT FROM
            (coalesce(sum(l.reserved),0),coalesce(sum(l.traces),0),coalesce(sum(l.sessions),0))
            OR EXISTS (SELECT 1 FROM drift d WHERE d.project_id=c.project_id AND d.period_start=c.period_start)
            AS repair
        FROM candidates c LEFT JOIN ledger l USING(project_id,period_start)
        GROUP BY c.project_id,c.period_start,c.reserved,c.traces,c.sessions ORDER BY c.project_id, c.period_start
    """),
            {"limit": limit},
        )
    ).all()
    repaired = 0
    for project, period, repair in checked:
        # Never recreate a projection for a project deleted during the scan.
        key = [Meter.project_id == project, Meter.period_start == period]
        if not await db.scalar(select(Meter.project_id).where(*key).with_for_update(skip_locked=True)):
            continue
        if repair:
            await DecisionLedger(db).rebuild_meter(project, period)
            repaired += 1
        else:
            await db.execute(update(Meter).where(*key).values(reconciled_at=func.now()))
    return repaired


async def compact_attempts(db: AsyncSession, limit: int = 2048) -> int:
    """Fold receipts older than 48 hours into durable operational totals, once.

    Unresolved reservations are left alone. Only rows returned from the
    delete contribute to the archive. The statement rolls back as one unit.
    """
    return await db.scalar(
        text("""
        WITH batch AS MATERIALIZED (
            SELECT a.id,u.org_id,u.kind,coalesce(a.period_start,u.period_start) AS period
            FROM decision_eval_attempts a JOIN decision_eval_usage u USING(project_id,scan_id)
            WHERE a.created_at<now()-interval '48 hours' AND a.id IS DISTINCT FROM u.reservation
            ORDER BY a.created_at,a.id LIMIT :limit FOR UPDATE OF a SKIP LOCKED
        ), removed AS (
            DELETE FROM decision_eval_attempts a USING batch b WHERE a.id=b.id
            RETURNING a.project_id,b.period,(a.created_at AT TIME ZONE 'UTC')::date AS day,
                      b.kind,a.model,a.bundle,a.price_revision,a.outcome,b.org_id,a.retry,
                      a.input_tokens,a.estimated_tokens,a.cost_nano_usd
        ), archived AS (
            INSERT INTO decision_attempt_days AS d
                (project_id,period_start,day,kind,model,bundle,price_revision,outcome,org_id,
                 attempts,retries,unknown_usage,estimated_tokens,input_tokens,cost_nano_usd)
            SELECT project_id,period,day,kind,model,bundle,price_revision,outcome,org_id,
                count(*),count(*) FILTER(WHERE retry), count(*) FILTER(WHERE input_tokens IS NULL),
                sum(estimated_tokens), coalesce(sum(input_tokens),0),coalesce(sum(cost_nano_usd),0)
            FROM removed GROUP BY 1,2,3,4,5,6,7,8,9 ORDER BY 1,2,3,4,5,6,7,8
            ON CONFLICT (project_id,period_start,day,kind,model,bundle,price_revision,outcome)
            DO UPDATE SET attempts=d.attempts+excluded.attempts, retries=d.retries+excluded.retries,
                unknown_usage=d.unknown_usage+excluded.unknown_usage,
                estimated_tokens=d.estimated_tokens+excluded.estimated_tokens,
                input_tokens=d.input_tokens+excluded.input_tokens, cost_nano_usd=d.cost_nano_usd+excluded.cost_nano_usd
        ) SELECT count(*) FROM removed
    """),
        {"limit": limit},
    )

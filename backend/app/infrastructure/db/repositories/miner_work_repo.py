"""Fair PostgreSQL leasing, fenced completion and bounded evidence reads."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import String, and_, case, cast, func, or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.evals.metrics.system_one.metric import TRAJECTORY_METRICS
from app.core.miner.entities import Claim, PriorScan
from app.core.miner.evidence import MAX_FIELD_BYTES, MAX_SPANS, MAX_TURNS
from app.core.miner.policy import Policy, State
from app.core.traces.entities import Span, Trace
from app.infrastructure.db.models import (
    DecisionAttemptModel as Attempt,
    DecisionUsageModel as Usage,
    MinerAssessmentModel as Assessment,
    MinerBackfillModel as Backfill,
    MinerPolicyModel as Miner,
    MinerTargetModel as Target,
    SpanModel,
    TraceModel,
)
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_repo import complete_drain, erased_source, invalidate
from app.registry.settings import settings

# Compute service by organization, then rotate through its own projects. Empty projects
# have no candidates. A dedicated backfill turn prevents starvation on busy projects.
_CANDIDATES = text("""
WITH eligible AS (
 SELECT p.project_id,j.org_id,p.scheduled_at,
   sum(CASE WHEN p.scheduled_at>now()-interval '5 minutes'
       THEN p.scheduled_tokens*exp(-greatest(0,extract(epoch FROM now()-p.scheduled_at))/60.0)
       ELSE 0 END) OVER (PARTITION BY j.org_id) AS served
 FROM miner_policy p JOIN projects j ON j.id=p.project_id
 WHERE p.state='RUNNING'
   AND NOT coalesce((SELECT suspended FROM miner_dispatch_changes ORDER BY revision DESC LIMIT 1),false)
), due AS (
 SELECT e.*,next_job.kind,
   row_number() OVER (PARTITION BY e.org_id ORDER BY e.scheduled_at NULLS FIRST,e.project_id) AS turn
 FROM eligible e
 CROSS JOIN LATERAL (
   SELECT t.kind FROM miner_targets t WHERE t.project_id=e.project_id AND t.due_at<=now() AND t.lease IS NULL
   ORDER BY t.origin,t.due_at,t.id LIMIT 1
 ) next_job
)
SELECT p.project_id,d.org_id,p.version,p.policy,p.history_turn,d.served,d.kind
FROM due d JOIN miner_policy p ON p.project_id=d.project_id
WHERE p.state='RUNNING' ORDER BY d.turn,d.served,d.scheduled_at NULLS FIRST,p.project_id LIMIT :n
FOR NO KEY UPDATE OF p SKIP LOCKED
""")


# One set of indexed, bounded scans for all selected projects. Select history
# only into spare capacity or its reserved turn. The two SKIP LOCKED scans
# avoid head-of-line blocking behind a trace update. Only the returned rows
# contribute to organizational service, never the requested slot count.
_LEASE = text("""
WITH allocations AS MATERIALIZED (
 SELECT * FROM unnest(CAST(:projects AS uuid[]), CAST(:slots AS int[]), CAST(:reserved AS int[]))
 AS a(project,capacity,history)
), live AS MATERIALIZED (
 SELECT a.project,a.capacity,r.id,row_number() OVER(PARTITION BY a.project ORDER BY r.due_at,r.id) AS ord
 FROM allocations a CROSS JOIN LATERAL (
    SELECT id,due_at FROM miner_targets
    WHERE project_id=a.project AND due_at<=now() AND lease IS NULL AND origin='live'
    ORDER BY due_at,id LIMIT a.capacity FOR UPDATE SKIP LOCKED
 ) r
), history AS MATERIALIZED (
 SELECT a.project,r.id FROM allocations a CROSS JOIN LATERAL (
    SELECT id FROM miner_targets
    WHERE project_id=a.project AND due_at<=now() AND lease IS NULL AND origin IN ('catch_up','backfill')
    ORDER BY due_at,id LIMIT greatest(a.history,a.capacity-(SELECT count(*) FROM live l WHERE l.project=a.project))
    FOR UPDATE SKIP LOCKED
 ) r
), chosen AS (
 SELECT project,id FROM live l WHERE ord<=capacity-(SELECT count(*) FROM history h WHERE h.project=l.project)
 UNION ALL SELECT project,id FROM history
), claimed AS (
 UPDATE miner_targets t SET lease=gen_random_uuid(),expires_at=now()+make_interval(secs=>:duration)
 FROM chosen c WHERE t.id=c.id AND t.project_id=c.project
 RETURNING t.project_id,t.id,t.generation,t.lease,t.kind,t.origin
), service AS (
 SELECT project_id,count(*) AS grants,sum(CASE WHEN kind='trace' THEN CAST(:trace AS int) ELSE CAST(:session AS int) END) AS tokens
 FROM claimed GROUP BY project_id
), rotated AS (
 UPDATE miner_policy p SET scheduled_at=now(),history_turn=mod(p.history_turn+s.grants,10),
     scheduled_tokens=CASE WHEN p.scheduled_at>now()-interval '5 minutes'
       THEN round(p.scheduled_tokens*exp(-greatest(0,extract(epoch FROM now()-p.scheduled_at))/60.0))
       ELSE 0 END+s.tokens
 FROM service s WHERE p.project_id=s.project_id
)
SELECT * FROM claimed ORDER BY project_id,id
""")


def allocate_slots(debt: dict[UUID, int], cost: dict[UUID, int], limit: int) -> dict[UUID, int]:
    """Share capacity by projected tokens, including the guaranteed first turn."""
    slots = dict.fromkeys(debt, 1)
    for _ in range(limit - len(debt)):
        org = min(debt, key=lambda org: debt[org] + slots[org] * cost[org])
        slots[org] += 1
    return slots


def evidence_batches(claims: list[Claim], byte_limit: int) -> Iterator[list[Claim]]:
    """Bound raw variable-width evidence per SQL snapshot, independent of provider concurrency.

    Charge the maximum for each projected field before fetching any data.
    Include a header allowance for bounded names and identifiers and one
    overflow row used to detect omitted evidence.
    """
    header = 5 * MAX_FIELD_BYTES
    worst = {"session": (MAX_TURNS + 1) * header, "trace": header + (MAX_SPANS + 1) * 4 * MAX_FIELD_BYTES}
    batch = []
    used = 0
    for claim in claims:
        cost = worst[claim.kind]
        if cost > byte_limit:
            raise ValueError("A single evidence projection exceeds the worker byte limit.")
        if used + cost > byte_limit or len(batch) == 32:
            yield batch
            batch, used = [], 0
        batch.append(claim)
        used += cost
    if batch:
        yield batch


def clear_lease(t: Target) -> None:
    """Release one worker fence without losing any newer generation's due time."""
    t.lease = t.expires_at = t.authorized_at = None


async def finish(
    db: AsyncSession, miner: Miner, t: Target, *, preserve_due: bool = False, previous_at: datetime | None = None
) -> None:
    """Close a claim, advance a bounded history job, and finish an ordinary drain."""
    if not preserve_due:
        if t.current_id is None and t.quality == "waiting":
            t.quality = "unavailable"
            t.reason = t.reason or "superseded"
        t.due_at = None
        t.first_dirty = None
        if t.backfill_id:
            job = await db.get(Backfill, (t.project_id, t.backfill_id), with_for_update=True)
            if job:
                job.completed += 1
                if job.status == "queued" and job.completed >= job.enqueued:
                    job.status = "complete"
            t.backfill_id = None
            t.origin = "live"
    clear_lease(t)
    await db.flush()
    await complete_drain(db, miner)
    await invalidate(db, t.project_id, t.id, kind=t.kind, source_at=t.source_at, previous_at=previous_at)


async def expire_claim(db: AsyncSession, miner: Miner, t: Target) -> None:
    """Close one locked, expired lease whether the worker or the reaper observes it first."""
    attempt = await db.get(Attempt, t.lease)
    if attempt and attempt.project_id == t.project_id:
        attempt.outcome = "lease_expired"
        await DecisionLedger(db).release(t.project_id, attempt.scan_id, t.lease)
    elif not t.authorized_at:
        # Bound a poison source that fails before authorization. Authorized
        # attempts have already been counted at the dispatch fence.
        t.attempts += 1
    retry = miner.state == State.RUNNING and t.attempts < settings.MINER_MAX_ATTEMPTS and t.due_at is not None
    if not t.current_id:
        if not retry:
            t.quality = "unavailable"
        t.reason = "lease expired"
    await finish(db, miner, t, preserve_due=retry)


async def locked_target(db: AsyncSession, c: Claim) -> tuple[Miner | None, Target | None]:
    """Always acquire the control fence before the target to avoid inversion with pause."""
    # NO KEY UPDATE serializes writers and lifecycle changes, while remaining
    # compatible with the KEY SHARE that ingestion takes for target FKs.
    policy = aliased(
        Miner, select(Miner).where(Miner.project_id == c.project_id).with_for_update(key_share=True).cte("policy")
    )
    # The target lookup depends on the locked policy. Keep that dependency
    # explicit, including when the claim was deleted or already replaced.
    target = aliased(
        Target,
        select(Target)
        .where(Target.project_id == policy.project_id, Target.id == c.target_id, Target.lease == c.lease)
        .with_for_update()
        .correlate(policy)
        .lateral("claimed"),
    )
    result = await db.execute(
        select(policy, target).select_from(policy).outerjoin(target, true()).execution_options(populate_existing=True)
    )
    return result.one_or_none() or (None, None)


async def prior_scan(db: AsyncSession, c: Claim, scan_id: str) -> PriorScan | None:
    """Look up a retained conversation snapshot after a task moves out or back in."""
    result_count = (
        select(func.count(Assessment.id))
        .where(
            Assessment.project_id == c.project_id, Assessment.target_id == c.target_id, Assessment.scan_id == scan_id
        )
        .scalar_subquery()
    )
    row = (
        await db.execute(
            select(Usage.settled_at, result_count).where(
                Usage.org_id == c.org_id,
                Usage.project_id == c.project_id,
                Usage.scan_id == scan_id,
                Usage.status == "settled",
                Usage.kind == c.kind,
                Usage.source == "miner",
            )
        )
    ).one_or_none()
    return PriorScan(row[0], row[1] - 1) if row and row[1] else None


def current(c: Claim, t: Target, now: datetime) -> bool:
    """Identity, source generation and lease expiration jointly fence stale work."""
    return t.lease == c.lease and t.generation == c.generation and t.expires_at > now


def _bounded(col):
    # Cast in PostgreSQL so compressed oversized JSON cannot become an enormous Python object.
    return case((func.octet_length(cast(col, String)) <= MAX_FIELD_BYTES, col), else_=None).label(col.name)


def _oversized(*cols):
    return or_(*(func.octet_length(cast(col, String)) > MAX_FIELD_BYTES for col in cols)).label("oversized")


def _header():
    t = TraceModel.__table__.c
    return (
        t.trace_id,
        t.created_at,
        t.project_id,
        t.name,
        t.started_at,
        t.ended_at,
        t.status,
        t.session_id,
        t.user_id,
        _bounded(t.tags),
        t.environment,
        t.release,
        _bounded(t.input),
        _bounded(t.output),
        _bounded(t.metadata),
        _oversized(t.input, t.output, t.metadata, t.tags),
    )


async def read_sources(db: AsyncSession, claims: list[Claim]) -> dict[int, tuple[Target, list[Trace], bool]]:
    """Load one batch of bounded projections with one header and one lateral span query."""
    if not claims:
        return {}
    owners = {c.target_id: c.project_id for c in claims}
    targets = list(
        await db.scalars(
            select(Target).where(Target.id.in_(owners.keys()), Target.project_id.in_(set(owners.values())))
        )
    )
    mapped = {t.id: (t, [], False) for t in targets if owners[t.id] == t.project_id}
    traces = {t.trace_id: t.id for t in targets if t.trace_id and t.id in mapped}
    t = TraceModel.__table__.c
    if traces:
        rows = (
            await db.execute(
                select(*_header()).where(
                    t.trace_id.in_(traces.keys()), t.project_id.in_(set(owners.values())), ~erased_source()
                )
            )
        ).mappings()
        for row in rows:
            key = traces[row["trace_id"]]
            if row["project_id"] == owners[key]:
                trace = Trace.model_validate({**row, "tags": row["tags"] or [], "metadata": row["metadata"] or {}})
                mapped[key] = (mapped[key][0], [trace], bool(row["oversized"]))
        s = SpanModel.__table__.c
        trajectory = {
            c.target_id
            for c in claims
            if c.kind == "trace" and TRAJECTORY_METRICS.intersection(c.policy.names("trace"))
        }
        expanded = [key for key, target in traces.items() if target in trajectory]
        payload = s.kind.in_(["TOOL", "RETRIEVER"])
        columns = (s.input, s.output, s.error)
        bodies = [_bounded(col) for col in columns]
        oversized = _oversized(*columns)
        if expanded:
            # Extra spans contribute only structural facts. Avoid loading even
            # bounded LLM prompts or inflating the normal automatic scan.
            bodies = [case((payload, body), else_=None).label(body.name) for body in bodies]
            oversized = case((payload, oversized), else_=False).label("oversized")
        spans = (
            select(
                s.trace_id,
                s.span_id,
                s.parent_span_id,
                s.kind,
                s.status,
                s.started_at,
                s.ended_at,
                s.name,
                *bodies,
                oversized,
                case((s.metadata["role"].astext == "task", "task"), else_=None).label("role"),
            )
            .where(s.trace_id == t.trace_id, or_(payload, s.trace_id.in_(expanded)) if expanded else payload)
            .order_by(s.started_at, s.span_id)
            .limit(MAX_SPANS + 1)
            .lateral()
        )
        # A tombstoned or missing header must prevent even a speculative
        # tool-payload read in this same consistent snapshot.
        visible_ids = [key for key, target_id in traces.items() if mapped[target_id][1]]
        rows = (
            await db.execute(
                select(spans)
                .select_from(TraceModel.__table__.join(spans, true()))
                .where(t.trace_id.in_(visible_ids), t.project_id.in_(set(owners.values())))
            )
        ).mappings()
        for row in rows:
            key = traces[row["trace_id"]]
            target, source, large = mapped[key]
            if source:
                if row["oversized"] or len(source[0].spans) >= MAX_SPANS:
                    mapped[key] = (target, source, True)
                else:
                    source[0].spans.append(Span.model_validate({**row, "metadata": {"role": row["role"]}}))
    # One lateral query for all conversations; no tool payloads or growing span histories.
    sessions = [key for key, (target, _, _) in mapped.items() if target.kind == "session"]
    if sessions:
        # Recheck every turn, including pre-activation and paused gaps. Only a
        # previously approved member can be reused across a prospective restart.
        blocked = {c.target_id: c.policy.excluded_tools for c in claims}
        tool_names = {name for names in blocked.values() for name in names}
        extra = []
        if tool_names:
            extra.append(
                select(func.array_agg(func.distinct(SpanModel.name)))
                .where(SpanModel.trace_id == t.trace_id, SpanModel.kind == "TOOL", SpanModel.name.in_(tool_names))
                .correlate(TraceModel.__table__)
                .scalar_subquery()
                .label("excluded")
            )
        turns = (
            select(*_header(), erased_source().label("erased"), *extra)
            .where(t.project_id == Target.project_id, t.session_id == Target.conversation_id)
            .order_by(t.started_at, t.trace_id)
            .limit(MAX_TURNS + 1)
            .lateral()
        )
        rows = (
            await db.execute(
                select(
                    Target.id.label("target"),
                    Miner.since,
                    Backfill.start.label("window_start"),
                    Backfill.end.label("window_end"),
                    turns,
                )
                .select_from(Target)
                .join(Miner, Miner.project_id == Target.project_id)
                .outerjoin(Backfill, and_(Backfill.id == Target.backfill_id, Backfill.project_id == Target.project_id))
                .join(turns, true())
                .where(Target.id.in_(sessions), Target.project_id.in_(set(owners.values())))
            )
        ).mappings()
        for row in rows:
            key = row["target"]
            target, source, large = mapped[key]
            permitted = (
                row["window_start"] <= row["created_at"] < row["window_end"]
                if target.backfill_id and row["window_start"]
                else row["created_at"] >= row["since"] or row["trace_id"] in (target.turn_ids or ())
            )
            if (
                not permitted
                or row["erased"]
                or set(row.get("excluded") or ()).intersection(blocked[key])
                or row["oversized"]
                or len(source) >= MAX_TURNS
            ):
                mapped[key] = (target, source, True)
            else:
                source.append(
                    Trace.model_validate({**row, "tags": row["tags"] or [], "metadata": row["metadata"] or {}})
                )
    return mapped


class MinerWorkRepository:
    """Short independent transactions, with no network waits under row locks."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def claim(self, limit: int) -> list[Claim]:
        """Select organizations by estimated work, then rotate across projects with SKIP LOCKED."""
        if limit <= 0:
            return []
        result = []
        async with self.factory.begin() as db:
            candidates = (await db.execute(_CANDIDATES, {"n": min(limit, 32)})).all()
            if not candidates:
                return []
            # Give organizations equal first access to the batch independent of
            # project count. A tenant cannot multiply its share by opening projects.
            organizations = defaultdict(int)
            for row in candidates:
                organizations[row.org_id] += 1
            # Allocate at least one turn. Use the estimated token cost of the
            # next job for spare slots, then charge the actual claimed mix
            # in SQL. Decay recent service so new tenants cannot starve others.
            debt = {row.org_id: round(row.served) for row in candidates}
            cost = {}
            for row in candidates:
                cost.setdefault(
                    row.org_id, settings.MINER_TRACE_TOKENS if row.kind == "trace" else settings.MINER_SESSION_TOKENS
                )
            slots = allocate_slots(debt, cost, limit)
            chosen = {}
            for row in candidates:
                project, org = row.project_id, row.org_id
                if not slots[org]:
                    continue
                batch = (slots[org] + organizations[org] - 1) // organizations[org]
                slots[org] -= batch
                organizations[org] -= 1
                # Decayed token estimates can level off before reaching ten
                # jobs. Advance this rotation with actual grants in _LEASE.
                turns = (row.history_turn + batch) // 10
                chosen[project] = (org, Policy.model_validate(row.policy), row.version, batch, turns)
            if not chosen:
                return []
            rows = await db.execute(
                _LEASE,
                {
                    "projects": list(chosen),
                    "slots": [k[3] for k in chosen.values()],
                    "reserved": [k[4] for k in chosen.values()],
                    "duration": settings.MINER_LEASE_SECONDS,
                    "trace": settings.MINER_TRACE_TOKENS,
                    "session": settings.MINER_SESSION_TOKENS,
                },
            )
            for project, target, generation, lease, kind, origin in rows:
                org, policy, version, _, _ = chosen[project]
                result.append(Claim(project, org, target, generation, lease, kind, policy, version, origin))
        return result

    async def load(self, claims: list[Claim]) -> dict[int, tuple[Target, list[Trace], bool]]:
        """One consistent source snapshot per small work batch."""
        async with self.factory.begin() as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            return await read_sources(db, claims)

    async def recover(self, limit: int = 128) -> int:
        """Reap expired leases, including authorized work lost to worker death."""
        now = datetime.now(UTC)
        async with self.factory.begin() as db:
            rows = (
                await db.execute(
                    select(Target.project_id, Target.id, Target.lease)
                    .where(Target.lease.is_not(None), Target.expires_at <= now)
                    .order_by(Target.expires_at)
                    .limit(limit)
                )
            ).all()
        for project, id, lease in rows:
            async with self.factory.begin() as db:
                miner = await db.get(Miner, project, with_for_update={"key_share": True})
                t = await db.scalar(
                    select(Target)
                    .where(
                        Target.id == id, Target.project_id == project, Target.lease == lease, Target.expires_at <= now
                    )
                    .with_for_update(skip_locked=True)
                )
                if not t or not miner:
                    continue
                await expire_claim(db, miner, t)
        async with self.factory.begin() as db:
            await DecisionLedger(db).expire(now, limit)
        return len(rows)

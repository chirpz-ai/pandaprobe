"""Read only projected counts for Miner forecasts. Never read trace text into the API."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.evals.metrics.system_one.metric import PLAN_METRICS, RETRIEVAL_METRICS, TRAJECTORY_METRICS, canonical
from app.core.miner.entities import Estimate
from app.core.miner.evidence import MAX_TURNS
from app.core.miner.forecast import Day, Traffic
from app.core.miner.privacy import excluded_path, field_name
from app.infrastructure.db.models import (
    MinerChangeModel as Change,
    MinerErasureModel as Erasure,
    MinerPolicyModel as Miner,
    MinerTargetModel as Target,
    SpanModel as Span,
    TraceModel as Trace,
)
from app.infrastructure.db.repositories.miner_maintenance_repo import scope_filters, trusted_close
from app.infrastructure.db.repositories.miner_repo import ERASURE_SHARD, erased_source
from app.infrastructure.redis.miner_cache import ProjectionCache


class TrafficCache(ProjectionCache):
    """Only seven complete days of numeric estimates, separate from settlement data."""

    TTL = 180
    MAX_BYTES = 4096


async def sample(db: AsyncSession, redis, project: UUID, request: Estimate, start: datetime, end: datetime) -> Traffic:
    """Count distinct executions and project conversation activity across a bounded interval."""
    p = request.policy
    live = request.origin == "live"
    cache = None
    # Without a policy there is no erasure watermark to invalidate a pre-activation preview.
    if live and await db.scalar(select(Miner.project_id).where(Miner.project_id == project)):
        # Caps, thresholds and rate tuning do not change historical eligibility.
        # Share a short-lived estimate across previews, never a balance or price.
        fence = await db.scalar(
            select(Change.version).where(Change.project_id == project, Change.shard == ERASURE_SHARD)
        )
        relevant = p.model_dump(
            mode="json", exclude={"cap", "uncapped", "thresholds", "requests_per_minute", "trace_quiet_seconds"}
        )
        cache = TrafficCache(redis, project, "forecast-v3", canonical([fence, start.isoformat(), relevant]))
        value = await cache.get()
        if value:
            try:
                traffic = Traffic.model_validate_json(value)
                if len(traffic.days) == 7:
                    return traffic
            except ValidationError:
                pass

    where = [Trace.project_id == project, Trace.created_at >= start, Trace.created_at < end]
    if not live and not request.fresh:
        match = (
            Target.trace_id == Trace.trace_id
            if request.kind == "trace"
            else Target.conversation_id == Trace.session_id
        )
        where.append(
            ~select(Target.id)
            .where(Target.project_id == project, Target.kind == request.kind, Target.current_id.is_not(None), match)
            .exists()
        )
    constraints = scope_filters(p)
    if await db.scalar(
        select(Erasure.project_id).where(Erasure.project_id == project, Erasure.expires_at > func.now()).limit(1)
    ):
        # Avoid hashing the entire cohort when the project has no outstanding deletions.
        constraints.append(~erased_source())
    if p.excluded_tools:
        constraints.append(
            ~select(Span.span_id)
            .where(Span.trace_id == Trace.trace_id, Span.kind == "TOOL", Span.name.in_(p.excluded_tools))
            .exists()
        )
    hidden = frozenset(field_name(v) for v in p.excluded_fields)

    def present(col, name):
        if name in hidden:
            return literal(False)
        return func.coalesce(func.jsonb_typeof(col).in_(["string", "object", "array"]), False)

    inputs = present(Trace.input, "input")
    outputs = present(Trace.output, "output")
    checks = p.names("trace") if live or request.kind == "trace" else ()
    ready = []
    if {"bias", "toxicity", "pii_leakage"}.intersection(checks):
        ready.append(outputs)
    if {"answer_relevancy", "summarization"}.intersection(checks):
        ready.append(and_(inputs, outputs))
    if "task_completion" in checks:
        ready.append(
            and_(
                inputs,
                or_(outputs, Trace.status == "ERROR"),
                or_(Trace.session_id.is_(None), Trace.metadata_["miner.terminal"].astext == "true"),
            )
        )
    tools = select(Span.span_id).where(Span.trace_id == Trace.trace_id, Span.kind == "TOOL").exists()
    if "argument_correctness" in checks:
        ready.append(and_(inputs, tools))
    if "tool_correctness" in checks:
        ready.append(
            and_(
                inputs,
                tools,
                Trace.metadata_.has_key("miner.expected_tools"),
                Trace.metadata_.has_key("miner.available_tools"),
            )
        )
    if RETRIEVAL_METRICS.intersection(checks) and "retrievalcontext" not in hidden:
        retrieval = (
            select(Span.span_id)
            .where(Span.trace_id == Trace.trace_id, Span.kind == "RETRIEVER", Span.status != "ERROR")
            .exists()
        )
        if "faithfulness" in checks:
            ready.append(and_(outputs, retrieval))
        if "contextual_relevancy" in checks:
            ready.append(and_(inputs, retrieval))
    if TRAJECTORY_METRICS.intersection(checks):
        steps = select(Span.span_id).where(Span.trace_id == Trace.trace_id).exists()
        if not p.share_tools or {"tools", "toolscalled"}.intersection(hidden):
            steps = and_(steps, ~tools)
        if not p.share_retrieval:
            steps = and_(
                steps, ~select(Span.span_id).where(Span.trace_id == Trace.trace_id, Span.kind == "RETRIEVER").exists()
            )
        if {"steps", "spans", "kind", "status"}.intersection(hidden):
            steps = literal(False)
        if "step_efficiency" in checks:
            ready.append(and_(inputs, steps))
        if "confidence" in checks:
            ready.append(and_(inputs, outputs, steps))
    if PLAN_METRICS.intersection(checks):
        # Only test key presence and a literal heading. Detailed visibility,
        # redaction and completeness are checked at dispatch.
        plans = []
        if not (
            excluded_path(hidden, "metadata")
            or excluded_path(hidden, "metadata", "miner")
            or excluded_path(hidden, "metadata", "miner", "plan")
        ):
            plans.append(Trace.metadata_.has_key("miner.plan"))
        if not excluded_path(hidden, "output", "plan"):
            plans.append(
                and_(
                    outputs,
                    or_(
                        Trace.output.has_key("plan"),
                        and_(func.jsonb_typeof(Trace.output) == "string", Trace.output[()].astext.ilike("plan:%")),
                    ),
                )
            )
        plan = or_(False, *plans)
        if "plan_quality" in checks:
            ready.append(and_(inputs, plan))
        elif "plan_adherence" in checks:
            ready.append(and_(inputs, plan, steps))

    data = defaultdict(dict)
    day = func.date_trunc("day", Trace.created_at, "UTC")
    for at, n, eligible in await db.execute(
        select(day, func.count(), func.count().filter(or_(False, *ready)))
        .select_from(Trace)
        .where(*where, *constraints)
        .group_by(day)
    ):
        data[at.date()].update(tasks=n, traces=eligible)

    if p.session_enabled and (live or request.kind == "session"):
        # Match live settlement using ingestion gaps. A historical request
        # buys at most one snapshot per conversation, regardless of gaps.
        trusted = trusted_close(p, live=live)
        next_at = func.lead(Trace.created_at).over(
            partition_by=Trace.session_id, order_by=[Trace.created_at, Trace.trace_id]
        )
        retention_only = p.names("session") == ("knowledge_retention",)
        # A first reply alone cannot demonstrate retention. Count only
        # settlements with a preceding exchange, even across quiet gaps.
        history = (
            [
                func.count()
                .filter(outputs)
                .over(partition_by=Trace.session_id, order_by=[Trace.created_at, Trace.trace_id])
                .label("reply_count")
            ]
            if retention_only
            else []
        )
        turns = (
            select(
                Trace.session_id,
                Trace.user_id,
                Trace.environment,
                Trace.created_at,
                and_(*constraints, inputs).label("eligible"),
                outputs.label("reply"),
                *history,
                trusted.label("closed"),
                next_at.label("next_at"),
            )
            .where(*where, Trace.session_id.is_not(None), Trace.session_id != "")
            .subquery()
            .c
        )
        quiet = timedelta(seconds=p.session_quiet_seconds)
        settled = or_(turns.closed, turns.created_at + quiet <= func.coalesce(turns.next_at, func.now()))
        if retention_only:
            settled = and_(settled, turns.reply_count >= 2)
        snapshots = (
            func.least(1 + p.max_reopens, func.count().filter(settled))
            if live
            else func.count().filter(settled, turns.next_at.is_(None))
        )
        candidates = (
            select(turns.session_id, func.max(turns.created_at).label("latest"), snapshots.label("snapshots"))
            .group_by(turns.session_id)
            .having(
                func.count() <= MAX_TURNS,
                func.min(turns.user_id).is_not_distinct_from(func.max(turns.user_id)),
                func.count(turns.user_id).in_([0, func.count()]),
                func.min(turns.environment).is_not_distinct_from(func.max(turns.environment)),
                func.count(turns.environment).in_([0, func.count()]),
                func.bool_and(func.coalesce(turns.eligible, False)),
                func.bool_or(turns.reply),
            )
            .subquery()
        )
        closed = [candidates.c.snapshots > 0]
        if not live:
            # A partial historical conversation cannot be sent for global assessment.
            sibling = aliased(Trace)
            closed.append(
                ~select(sibling.trace_id)
                .where(
                    sibling.project_id == project,
                    sibling.session_id == candidates.c.session_id,
                    or_(sibling.created_at < start, sibling.created_at >= end),
                )
                .exists()
            )
        bucket = func.date_trunc("day", candidates.c.latest, "UTC")
        for at, n, all_scans in await db.execute(
            select(bucket, func.count(), func.sum(candidates.c.snapshots)).where(*closed).group_by(bucket)
        ):
            data[at.date()].update(sessions=n, reopens=int(all_scans) - n)
    if live:
        days = [Day(**data[(start + timedelta(days=i)).date()]) for i in range(7)]
    else:
        days = [Day(**values) for values in data.values()] or [Day()]
    traffic = Traffic(days=tuple(days))
    if cache:
        await cache.put(traffic.model_dump_json().encode())
    return traffic

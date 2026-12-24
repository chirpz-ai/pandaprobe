"""PostgreSQL implementation of the Trace repository.

Translates between ORM models and pure domain entities for traces
and their child spans.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Row, bindparam, cast, func, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.types import Float, Integer, String

from app.core.traces.entities import Span, Trace
from app.infrastructure.db.models import SpanModel, TraceModel
from app.infrastructure.db.repositories.miner_capture_repo import capture, erase, with_capture
from app.registry.exceptions import ConflictError
from app.registry.constants import (
    AnalyticsGranularity,
    SessionSortBy,
    SortOrder,
    SpanKind,
    SpanStatusCode,
    TraceSortBy,
    TraceStatus,
)

# Fields that are NOT NULL in the DB — ignore explicit None to avoid constraint violations.
_TRACE_NOT_NULL = frozenset({"name", "status", "tags"})
_SPAN_NOT_NULL = frozenset({"name", "kind", "status"})


def _escape_like(value: str) -> str:
    """Escape ``%`` and ``_`` so they are treated as literals in ILIKE patterns."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# A constant, typed statement keeps the hot path eligible for SQLAlchemy's
# compilation cache. The RETURNING subquery reads the pre-write snapshot even
# in session-only mode. A project without a policy needs no second round trip.
_UPSERT_TRACE = """
    INSERT INTO traces AS t (trace_id, project_id, name, status, input, output, metadata, started_at, ended_at,
                             session_id, user_id, tags, environment, release, created_at)
    SELECT :trace_id, :project_id, :name, :status, :input, :output, :metadata, :started_at, :ended_at,
           :session_id, :user_id, :tags, :environment, :release, :created_at
    -- INSERT ON CONFLICT can become a fresh insert after a concurrent
    -- delete, even though this statement cannot yet see its tombstone.
    -- If a visible predecessor disappears, take the fresh-snapshot retry.
    WHERE NOT EXISTS (
        SELECT 1 FROM traces seen
        WHERE seen.trace_id=:trace_id AND seen.project_id=:project_id
          AND NOT EXISTS (
              SELECT 1 FROM traces locked
              WHERE locked.trace_id=seen.trace_id AND locked.project_id=seen.project_id
              FOR NO KEY UPDATE
          )
    )
    ON CONFLICT (trace_id) DO UPDATE SET
        name = excluded.name, status = excluded.status,
        input = coalesce(excluded.input, t.input), output = coalesce(excluded.output, t.output),
        metadata = t.metadata || excluded.metadata, started_at = excluded.started_at,
        ended_at = coalesce(excluded.ended_at, t.ended_at), session_id = coalesce(excluded.session_id, t.session_id),
        user_id = coalesce(excluded.user_id, t.user_id),
        tags = ARRAY(SELECT DISTINCT tag FROM unnest(t.tags || excluded.tags) AS tag),
        environment = coalesce(excluded.environment, t.environment), release = coalesce(excluded.release, t.release)
    WHERE t.project_id = excluded.project_id AND t.xmin = (
        SELECT old.xmin FROM traces old WHERE old.trace_id=t.trace_id AND old.project_id=t.project_id
    )
    RETURNING t.trace_id, t.project_id, t.started_at, t.environment, t.release, t.name, t.session_id, t.status,
              t.created_at, t.tags, t.metadata,
        CASE WHEN :session_id IS NOT NULL THEN
            (SELECT old.session_id FROM traces old WHERE old.trace_id = t.trace_id AND old.project_id = t.project_id)
        END AS prior_session
"""
_TRACE_BINDINGS = tuple(
    bindparam(column.name, type_=JSONB(none_as_null=True) if column.name in {"input", "output"} else column.type)
    for column in TraceModel.__table__.c
)
_STORE_TRACE = with_capture(_UPSERT_TRACE).bindparams(*_TRACE_BINDINGS)


# jsonb_populate_recordset uses the destination types for UUIDs, UTC times
# and nullable JSON. Explicit column lists keep future defaults intact.
_STORE_SPANS = text("""
    INSERT INTO spans AS s (span_id, trace_id, parent_span_id, name, kind, status, input, output, model, token_usage,
                            metadata, started_at, ended_at, error, completion_start_time, model_parameters, cost)
    SELECT span_id, trace_id, parent_span_id, name, kind, status, input, output, model, token_usage,
           metadata, started_at, ended_at, error, completion_start_time, model_parameters, cost
    FROM jsonb_populate_recordset(null::spans, :batch)
    ORDER BY span_id
    ON CONFLICT (span_id) DO UPDATE SET
        name = excluded.name, kind = excluded.kind, status = excluded.status,
        input = coalesce(excluded.input, s.input), output = coalesce(excluded.output, s.output),
        model = coalesce(excluded.model, s.model), token_usage = coalesce(excluded.token_usage, s.token_usage),
        metadata = s.metadata || excluded.metadata, started_at = excluded.started_at,
        ended_at = coalesce(excluded.ended_at, s.ended_at), error = coalesce(excluded.error, s.error),
        completion_start_time = coalesce(excluded.completion_start_time, s.completion_start_time),
        model_parameters = coalesce(excluded.model_parameters, s.model_parameters), cost = coalesce(excluded.cost, s.cost)
    WHERE s.trace_id = excluded.trace_id
    RETURNING s.span_id
""").bindparams(bindparam("batch", type_=JSONB))


class TraceRepository:
    """Concrete trace repository backed by PostgreSQL + SQLAlchemy."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # -- Upsert ----------------------------------------------------------

    async def upsert_trace(self, trace: Trace) -> Trace:
        """Insert or merge a trace and its spans using ON CONFLICT.

        Merge semantics:
        - Non-null incoming scalar fields overwrite existing values.
        - ``metadata`` is shallow-merged (existing || incoming).
        - ``tags`` are union-merged (array of distinct values).
        """
        vals: dict[str, Any] = dict(
            trace_id=trace.trace_id,
            project_id=trace.project_id,
            name=trace.name,
            status=trace.status.value,
            input=trace.input,
            output=trace.output,
            metadata=trace.metadata,
            started_at=trace.started_at,
            ended_at=trace.ended_at,
            session_id=trace.session_id,
            user_id=trace.user_id,
            tags=trace.tags,
            environment=trace.environment,
            release=trace.release,
        )

        # A changed or deleted predecessor needs a new READ COMMITTED
        # snapshot for prior membership, source hour and deletion markers.
        # An ownership conflict still matches neither statement.
        vals.update(project=trace.project_id, created_at=datetime.now(UTC))
        matched = (await self._session.execute(_STORE_TRACE, vals)).first()
        if matched is None:
            matched = (await self._session.execute(_STORE_TRACE, vals)).first()
        if matched is None:
            raise ConflictError("Trace identifier unavailable in this project.")
        await self._upsert_spans(trace.spans, trace.trace_id)
        await self._session.flush()
        return trace

    async def _upsert_spans(self, spans: list[Span], trace_id: UUID) -> None:
        """Use one INSERT RETURNING to verify every owner in bounded batches.

        PostgreSQL cannot update the same row twice in one INSERT. A duplicate
        starts a new batch, preserving ordered partial updates from streaming SDKs.
        """
        if not spans:
            return
        if any(span.trace_id != trace_id for span in spans):
            raise ConflictError("Invalid span owner.")
        batch: dict[UUID, dict] = {}
        for index, span in enumerate(spans):
            batch[span.span_id] = span.model_dump(mode="json")
            if len(batch) >= 512 or index == len(spans) - 1 or spans[index + 1].span_id in batch:
                accepted = (await self._session.scalars(_STORE_SPANS, {"batch": list(batch.values())})).all()
                if len(accepted) != len(batch):
                    raise ConflictError("Span identifier unavailable in this trace.")
                batch.clear()

    # -- Update -----------------------------------------------------------

    async def update_trace(
        self,
        trace_id: UUID,
        project_id: UUID,
        **fields: Any,
    ) -> TraceModel | None:
        """Selectively update trace fields.  Returns the updated ORM row or None.

        Spans are intentionally *not* eager-loaded: an update touches only trace
        columns, and a long-running trace can hold tens of megabytes of span
        payloads.  Callers must map the row with ``include_spans=False``, since the
        relationship cannot lazy-load on an async session.
        """
        stmt = (
            select(TraceModel)
            .where(
                TraceModel.trace_id == trace_id,
                TraceModel.project_id == project_id,
            )
            .with_for_update()
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        previous = row.session_id
        for key, value in fields.items():
            if key in ("trace_id", "project_id", "created_at"):
                raise ConflictError("Trace identity is immutable.")
            if value is None and key in _TRACE_NOT_NULL:
                continue
            if key == "metadata":
                existing = row.metadata_ or {}
                row.metadata_ = {**existing, **(value or {})}
            elif key == "status":
                row.status = value.value if hasattr(value, "value") else value
            else:
                setattr(row, key, value)

        await self._session.flush()
        await capture(self._session, project_id, [trace_id], previous)
        return row

    async def update_span(
        self,
        span_id: UUID,
        trace_id: UUID,
        project_id: UUID,
        **fields: Any,
    ) -> SpanModel | None:
        """Selectively update span fields.  Returns the updated ORM row or None."""
        stmt = (
            select(SpanModel)
            .join(TraceModel, SpanModel.trace_id == TraceModel.trace_id)
            .where(
                SpanModel.span_id == span_id,
                SpanModel.trace_id == trace_id,
                TraceModel.project_id == project_id,
            )
            .with_for_update()
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None

        for key, value in fields.items():
            if key in ("span_id", "trace_id"):
                raise ConflictError("Span identity is immutable.")
            if value is None and key in _SPAN_NOT_NULL:
                continue
            if key == "metadata":
                existing = row.metadata_ or {}
                row.metadata_ = {**existing, **(value or {})}
            elif key == "status":
                row.status = value.value if hasattr(value, "value") else value
            elif key == "kind":
                row.kind = value.value if hasattr(value, "value") else value
            else:
                setattr(row, key, value)

        await self._session.flush()
        await capture(self._session, project_id, [trace_id])
        return row

    # -- Span ingestion ---------------------------------------------------

    async def add_spans(
        self,
        trace_id: UUID,
        project_id: UUID,
        spans: list[Span],
    ) -> bool:
        """Bulk-upsert spans onto an existing trace.  Returns False if trace not found."""
        exists = (
            await self._session.execute(
                select(TraceModel.trace_id)
                .where(
                    TraceModel.trace_id == trace_id,
                    TraceModel.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if exists is None:
            return False

        await self._upsert_spans(spans, trace_id)
        await self._session.flush()
        await capture(self._session, project_id, [trace_id])
        return True

    # -- Read ------------------------------------------------------------------

    async def get_trace(self, trace_id: UUID, project_id: UUID) -> Trace | None:
        """Load a trace with its spans, scoped to a project."""
        stmt = (
            select(TraceModel)
            .options(selectinload(TraceModel.spans))
            .where(TraceModel.trace_id == trace_id, TraceModel.project_id == project_id)
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return self._to_trace(row) if row else None

    async def list_traces(
        self,
        project_id: UUID,
        limit: int = 50,
        offset: int = 0,
        *,
        session_id: str | None = None,
        status: TraceStatus | None = None,
        user_id: str | None = None,
        tags: list[str] | None = None,
        name: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        sort_by: TraceSortBy = TraceSortBy.STARTED_AT,
        sort_order: SortOrder = SortOrder.DESC,
    ) -> tuple[list[Row[Any]], int]:
        """Return paginated trace rows with computed stats and total count.

        Each returned Row has the TraceModel columns plus:
        span_count, total_tokens, total_cost, latency_ms.
        """
        t = TraceModel.__table__
        span_stats = self._span_stats_subquery(project_id)
        latency_expr = func.extract("epoch", t.c.ended_at - t.c.started_at) * 1000

        base = (
            select(
                t,
                func.coalesce(span_stats.c.span_count, 0).label("span_count"),
                func.coalesce(span_stats.c.total_tokens, 0).label("total_tokens"),
                func.coalesce(span_stats.c.total_cost, 0.0).label("total_cost"),
                latency_expr.label("latency_ms"),
            )
            .outerjoin(span_stats, t.c.trace_id == span_stats.c._trace_id)
            .where(t.c.project_id == project_id)
        )

        base = self._apply_trace_filters(
            base,
            t,
            session_id=session_id,
            status=status,
            user_id=user_id,
            tags=tags,
            name=name,
            started_after=started_after,
            started_before=started_before,
        )

        count_stmt = select(func.count()).select_from(base.with_only_columns(t.c.trace_id).subquery())
        total = (await self._session.execute(count_stmt)).scalar_one()

        sort_col = self._resolve_sort_column(sort_by, t, latency_expr)
        direction = sort_col.asc() if sort_order == SortOrder.ASC else sort_col.desc()

        data_stmt = base.order_by(direction).offset(offset).limit(limit)
        rows = (await self._session.execute(data_stmt)).all()

        return rows, total

    # -- Delete -----------------------------------------------------------

    async def delete_trace(self, trace_id: UUID, project_id: UUID) -> bool:
        """Hard-delete a trace (CASCADE removes spans).  Returns False if not found."""
        return bool(await self.batch_delete_traces(project_id, [trace_id]))

    # -- Batch ops --------------------------------------------------------

    async def batch_delete_traces(
        self,
        project_id: UUID,
        trace_ids: list[UUID],
    ) -> int:
        """Delete multiple traces.  Returns the number of rows removed."""
        return await erase(self._session, project_id, traces=trace_ids)

    async def batch_update_tags(
        self,
        project_id: UUID,
        trace_ids: list[UUID],
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
    ) -> int:
        """Atomically add and/or remove tags on multiple traces.

        Uses SQL-level array operations in a single UPDATE to avoid
        lost-update races under concurrent access.
        """
        t = TraceModel.__table__

        # Start from current tags
        expr: Any = t.c.tags

        # Remove first (so adds take precedence if a tag is in both lists)
        for tag in remove_tags or []:
            expr = func.array_remove(expr, tag)

        # Then add — concatenate and deduplicate
        if add_tags:
            combined = func.array_cat(expr, cast(add_tags, PG_ARRAY(String)))
            expr = cast(
                select(func.array_agg(func.distinct(text("unnest_val"))))
                .select_from(func.unnest(combined).alias("unnest_val"))
                .scalar_subquery(),
                PG_ARRAY(String),
            )

        result = await self._session.execute(
            update(t)
            .where(t.c.project_id == project_id, t.c.trace_id.in_(trace_ids))
            .values(tags=expr)
            .returning(t.c.trace_id)
        )
        changed = list(result.scalars())
        await capture(self._session, project_id, changed)
        return len(changed)

    # -- Session aggregation ---------------------------------------------------

    def _span_stats_subquery(self, project_id: UUID) -> Any:
        """Subquery: span-level stats (count, tokens, cost) grouped by trace_id.

        Scoped to a single project via a join to the traces table so
        that multi-tenant deployments don't aggregate the entire spans
        table.
        """
        return (
            select(
                SpanModel.trace_id.label("_trace_id"),
                func.count(SpanModel.span_id).label("span_count"),
                func.sum(
                    func.coalesce(cast(SpanModel.token_usage["prompt_tokens"].astext, Integer), 0)
                    + func.coalesce(cast(SpanModel.token_usage["completion_tokens"].astext, Integer), 0)
                ).label("total_tokens"),
                func.sum(func.coalesce(cast(SpanModel.cost["total"].astext, Float), 0)).label("total_cost"),
            )
            .join(TraceModel, SpanModel.trace_id == TraceModel.trace_id)
            .where(TraceModel.project_id == project_id)
            .group_by(SpanModel.trace_id)
            .subquery("span_stats")
        )

    async def list_sessions(
        self,
        project_id: UUID,
        limit: int = 50,
        offset: int = 0,
        *,
        user_id: str | None = None,
        has_error: bool | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        tags: list[str] | None = None,
        query: str | None = None,
        sort_by: SessionSortBy = SessionSortBy.RECENT,
        sort_order: SortOrder = SortOrder.DESC,
    ) -> tuple[list[Row[Any]], int]:
        """Return aggregated session summaries with total count."""
        t = TraceModel.__table__.alias("t")
        span_stats = self._span_stats_subquery(project_id)

        base_where = [t.c.project_id == project_id, t.c.session_id.isnot(None)]

        # Shared filter conditions applied to both the main query (via `t`)
        # and the correlated subqueries (via `TraceModel`) so that user_id
        # and tags are consistent with the aggregated stats.
        subq_where: list[Any] = [TraceModel.project_id == project_id]
        if started_after is not None:
            base_where.append(t.c.started_at >= started_after)
            subq_where.append(TraceModel.started_at >= started_after)
        if started_before is not None:
            base_where.append(t.c.started_at < started_before)
            subq_where.append(TraceModel.started_at < started_before)
        if user_id is not None:
            base_where.append(t.c.user_id == user_id)
            subq_where.append(TraceModel.user_id == user_id)
        if tags:
            base_where.append(t.c.tags.overlap(tags))
            subq_where.append(TraceModel.tags.overlap(tags))
        if query:
            pattern = f"%{_escape_like(query)}%"
            base_where.append(t.c.session_id.ilike(pattern))
            subq_where.append(TraceModel.session_id.ilike(pattern))

        total_tokens_expr = func.coalesce(func.sum(span_stats.c.total_tokens), 0)
        total_cost_expr = func.coalesce(func.sum(span_stats.c.total_cost), 0.0)
        total_span_count_expr = func.coalesce(func.sum(span_stats.c.span_count), 0)
        total_latency_expr = func.sum(func.extract("epoch", t.c.ended_at - t.c.started_at) * 1000)

        agg_stmt = (
            select(
                t.c.session_id,
                func.count(t.c.trace_id).label("trace_count"),
                func.min(t.c.started_at).label("first_trace_at"),
                func.max(t.c.ended_at).label("last_trace_at"),
                total_latency_expr.label("total_latency_ms"),
                func.bool_or(t.c.status == TraceStatus.ERROR.value).label("has_error"),
                (
                    select(TraceModel.user_id)
                    .where(
                        *subq_where,
                        TraceModel.session_id == t.c.session_id,
                        TraceModel.user_id.isnot(None),
                    )
                    .order_by(TraceModel.started_at.asc())
                    .limit(1)
                    .correlate(t)
                    .scalar_subquery()
                    .label("user_id")
                ),
                func.coalesce(
                    cast(
                        select(func.array_agg(func.distinct(text("unnest_val"))))
                        .select_from(
                            select(func.unnest(TraceModel.tags).label("unnest_val"))
                            .where(
                                *subq_where,
                                TraceModel.session_id == t.c.session_id,
                            )
                            .correlate(t)
                            .subquery()
                        )
                        .correlate(t)
                        .scalar_subquery(),
                        PG_ARRAY(String),
                    ),
                    text("'{}'"),
                ).label("tags"),
                total_span_count_expr.label("total_span_count"),
                total_tokens_expr.label("total_tokens"),
                total_cost_expr.label("total_cost"),
            )
            .outerjoin(span_stats, t.c.trace_id == span_stats.c._trace_id)
            .where(*base_where)
            .group_by(t.c.session_id)
        )

        if has_error is True:
            agg_stmt = agg_stmt.having(func.bool_or(t.c.status == TraceStatus.ERROR.value).is_(True))
        elif has_error is False:
            agg_stmt = agg_stmt.having(func.bool_or(t.c.status == TraceStatus.ERROR.value).is_(False))

        count_sub = agg_stmt.with_only_columns(t.c.session_id).subquery()
        total = (await self._session.execute(select(func.count()).select_from(count_sub))).scalar_one()

        sort_mapping: dict[SessionSortBy, Any] = {
            SessionSortBy.RECENT: func.max(t.c.created_at),
            SessionSortBy.TRACE_COUNT: func.count(t.c.trace_id),
            SessionSortBy.LATENCY: total_latency_expr,
            SessionSortBy.COST: total_cost_expr,
        }
        sort_col = sort_mapping.get(sort_by, func.max(t.c.created_at))
        direction = sort_col.asc() if sort_order == SortOrder.ASC else sort_col.desc()

        data_stmt = agg_stmt.order_by(direction).offset(offset).limit(limit)
        result = await self._session.execute(data_stmt)
        return list(result.all()), total

    async def get_session_summary(
        self,
        project_id: UUID,
        session_id: str,
    ) -> Row[Any] | None:
        """Return a single-row aggregated summary for one session.

        Includes trace-level aggregation (count, latency, error, tags)
        plus span-level rollups (span_count, tokens, cost) and session
        I/O (first trace input, last trace output).
        """
        t = TraceModel.__table__.alias("t")
        span_stats = self._span_stats_subquery(project_id)

        stmt = (
            select(
                t.c.session_id,
                func.count(t.c.trace_id).label("trace_count"),
                func.min(t.c.started_at).label("first_trace_at"),
                func.max(t.c.ended_at).label("last_trace_at"),
                func.sum(func.extract("epoch", t.c.ended_at - t.c.started_at) * 1000).label("total_latency_ms"),
                func.bool_or(t.c.status == TraceStatus.ERROR.value).label("has_error"),
                (
                    select(TraceModel.user_id)
                    .where(
                        TraceModel.project_id == project_id,
                        TraceModel.session_id == session_id,
                        TraceModel.user_id.isnot(None),
                    )
                    .order_by(TraceModel.started_at.asc())
                    .limit(1)
                    .correlate(t)
                    .scalar_subquery()
                    .label("user_id")
                ),
                func.coalesce(
                    cast(
                        select(func.array_agg(func.distinct(text("unnest_val"))))
                        .select_from(
                            select(func.unnest(TraceModel.tags).label("unnest_val"))
                            .where(
                                TraceModel.project_id == project_id,
                                TraceModel.session_id == session_id,
                            )
                            .subquery()
                        )
                        .correlate(t)
                        .scalar_subquery(),
                        PG_ARRAY(String),
                    ),
                    text("'{}'"),
                ).label("tags"),
                func.coalesce(func.sum(span_stats.c.span_count), 0).label("total_span_count"),
                func.coalesce(func.sum(span_stats.c.total_tokens), 0).label("total_tokens"),
                func.coalesce(func.sum(span_stats.c.total_cost), 0.0).label("total_cost"),
            )
            .outerjoin(span_stats, t.c.trace_id == span_stats.c._trace_id)
            .where(t.c.project_id == project_id, t.c.session_id == session_id)
            .group_by(t.c.session_id)
        )
        return (await self._session.execute(stmt)).one_or_none()

    async def get_session_traces(
        self,
        project_id: UUID,
        session_id: str,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[Trace], int]:
        """Return paginated full Trace entities (with spans) for a session."""
        count_stmt = (
            select(func.count())
            .select_from(TraceModel)
            .where(TraceModel.project_id == project_id, TraceModel.session_id == session_id)
        )
        total = (await self._session.execute(count_stmt)).scalar_one()

        data_stmt = (
            select(TraceModel)
            .options(selectinload(TraceModel.spans))
            .where(TraceModel.project_id == project_id, TraceModel.session_id == session_id)
            .order_by(TraceModel.started_at.asc())
            .offset(offset)
            .limit(limit)
        )
        rows = (await self._session.execute(data_stmt)).scalars().all()
        return [self._to_trace(r) for r in rows], total

    async def get_trace_span_stats(
        self,
        project_id: UUID,
        trace_ids: list[UUID],
    ) -> dict[UUID, tuple[int, float]]:
        """Return per-trace (total_tokens, total_cost) for the given trace IDs.

        Uses the same aggregation logic as ``_span_stats_subquery`` but
        filtered to specific traces for efficiency.
        """
        if not trace_ids:
            return {}

        span_stats = self._span_stats_subquery(project_id)
        stmt = select(
            span_stats.c._trace_id,
            span_stats.c.total_tokens,
            span_stats.c.total_cost,
        ).where(span_stats.c._trace_id.in_(trace_ids))
        rows = (await self._session.execute(stmt)).all()
        return {
            row._trace_id: (
                int(row.total_tokens) if row.total_tokens else 0,
                float(row.total_cost) if row.total_cost else 0.0,
            )
            for row in rows
        }

    async def delete_session(self, project_id: UUID, session_id: str) -> int:
        """Delete all traces (CASCADE removes spans) for a session.  Returns count."""
        return await erase(self._session, project_id, session=session_id)

    async def get_session_analytics(
        self,
        project_id: UUID,
        granularity: AnalyticsGranularity,
        started_after: datetime,
        started_before: datetime,
    ) -> list[Row[Any]]:
        """Time-bucketed session statistics.

        Uses a CTE that first aggregates per-session, then buckets those
        sessions by their first_trace_at.
        """
        t = TraceModel.__table__

        session_cte = (
            select(
                t.c.session_id,
                func.min(t.c.started_at).label("first_trace_at"),
                func.count(t.c.trace_id).label("trace_count"),
                func.sum(func.extract("epoch", t.c.ended_at - t.c.started_at) * 1000).label("duration_ms"),
            )
            .where(
                t.c.project_id == project_id,
                t.c.session_id.isnot(None),
                t.c.started_at >= started_after,
                t.c.started_at < started_before,
            )
            .group_by(t.c.session_id)
            .cte("session_cte")
        )

        stmt = (
            select(
                func.date_trunc(granularity.value, session_cte.c.first_trace_at).label("bucket"),
                func.count().label("session_count"),
                func.avg(session_cte.c.trace_count).label("avg_traces_per_session"),
                func.avg(session_cte.c.duration_ms).label("avg_session_duration_ms"),
            )
            .group_by(text("bucket"))
            .order_by(text("bucket"))
        )
        return list((await self._session.execute(stmt)).all())

    # -- Analytics --------------------------------------------------------

    async def get_activity_heatmap(
        self,
        project_id: UUID,
        started_after: datetime,
        started_before: datetime,
        *,
        by_session: bool,
    ) -> list[Row[Any]]:
        """Count starts by UTC hour of week without computing hourly latency percentiles."""
        t = TraceModel.__table__
        window = (
            t.c.project_id == project_id,
            t.c.started_at >= started_after,
            t.c.started_at < started_before,
        )
        if by_session:
            # Match session analytics: filter before taking each session's first trace.
            starts = (
                select(func.min(t.c.started_at).label("started_at"))
                .where(*window, t.c.session_id.isnot(None))
                .group_by(t.c.session_id)
            )
        else:
            starts = select(t.c.started_at).where(*window)

        utc = func.timezone("UTC", starts.subquery().c.started_at)
        slot = (func.extract("isodow", utc) - 1) * 24 + func.extract("hour", utc)
        stmt = (
            select(cast(slot, Integer).label("hour_of_week"), func.count().label("count"))
            .group_by("hour_of_week")
            .order_by("hour_of_week")
        )
        return list((await self._session.execute(stmt)).all())

    async def get_trace_analytics(
        self,
        project_id: UUID,
        granularity: AnalyticsGranularity,
        started_after: datetime,
        started_before: datetime,
    ) -> list[Row[Any]]:
        """Return time-bucketed trace statistics (volume, errors, latency)."""
        t = TraceModel.__table__
        latency_secs = func.extract("epoch", t.c.ended_at - t.c.started_at)

        stmt = (
            select(
                func.date_trunc(granularity.value, t.c.started_at).label("bucket"),
                func.count().label("trace_count"),
                func.count().filter(t.c.status == TraceStatus.ERROR.value).label("error_count"),
                (func.avg(latency_secs) * 1000).label("avg_latency_ms"),
                func.percentile_cont(0.5).within_group(latency_secs).op("*")(1000).label("p50_latency_ms"),
                func.percentile_cont(0.9).within_group(latency_secs).op("*")(1000).label("p90_latency_ms"),
                func.percentile_cont(0.99).within_group(latency_secs).op("*")(1000).label("p99_latency_ms"),
            )
            .where(
                t.c.project_id == project_id,
                t.c.started_at >= started_after,
                t.c.started_at < started_before,
            )
            .group_by(text("bucket"))
            .order_by(text("bucket"))
        )
        return list((await self._session.execute(stmt)).all())

    async def get_token_cost_analytics(
        self,
        project_id: UUID,
        granularity: AnalyticsGranularity,
        started_after: datetime,
        started_before: datetime,
    ) -> list[Row[Any]]:
        """Return time-bucketed token usage and cost from spans."""
        s = SpanModel.__table__
        t = TraceModel.__table__

        stmt = (
            select(
                func.date_trunc(granularity.value, s.c.started_at).label("bucket"),
                func.sum(
                    func.coalesce(cast(s.c.token_usage["prompt_tokens"].astext, Integer), 0)
                    + func.coalesce(cast(s.c.token_usage["completion_tokens"].astext, Integer), 0)
                ).label("total_tokens"),
                func.sum(func.coalesce(cast(s.c.token_usage["prompt_tokens"].astext, Integer), 0)).label(
                    "prompt_tokens"
                ),
                func.sum(func.coalesce(cast(s.c.token_usage["completion_tokens"].astext, Integer), 0)).label(
                    "completion_tokens"
                ),
                func.sum(func.coalesce(cast(s.c.cost["total"].astext, Float), 0)).label("total_cost"),
            )
            .join(t, s.c.trace_id == t.c.trace_id)
            .where(
                t.c.project_id == project_id,
                s.c.started_at >= started_after,
                s.c.started_at < started_before,
            )
            .group_by(text("bucket"))
            .order_by(text("bucket"))
        )
        return list((await self._session.execute(stmt)).all())

    async def get_top_models(
        self,
        project_id: UUID,
        started_after: datetime,
        started_before: datetime,
        limit: int = 10,
    ) -> list[Row[Any]]:
        """Return the most-used LLM models within spans."""
        s = SpanModel.__table__
        t = TraceModel.__table__

        stmt = (
            select(
                s.c.model,
                func.count().label("call_count"),
                func.sum(
                    func.coalesce(cast(s.c.token_usage["prompt_tokens"].astext, Integer), 0)
                    + func.coalesce(cast(s.c.token_usage["completion_tokens"].astext, Integer), 0)
                ).label("total_tokens"),
                func.sum(func.coalesce(cast(s.c.cost["total"].astext, Float), 0)).label("total_cost"),
            )
            .join(t, s.c.trace_id == t.c.trace_id)
            .where(
                t.c.project_id == project_id,
                s.c.model.isnot(None),
                s.c.started_at >= started_after,
                s.c.started_at < started_before,
            )
            .group_by(s.c.model)
            .order_by(func.count().desc())
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).all())

    # -- User aggregation -------------------------------------------------

    async def list_trace_users(
        self,
        project_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Row[Any]], int]:
        """Return user-level trace aggregation with total count."""
        t = TraceModel.__table__

        base = (
            select(
                t.c.user_id,
                func.count().label("trace_count"),
                func.min(t.c.started_at).label("first_seen"),
                func.max(t.c.started_at).label("last_seen"),
                func.count().filter(t.c.status == TraceStatus.ERROR.value).label("error_count"),
            )
            .where(t.c.project_id == project_id, t.c.user_id.isnot(None))
            .group_by(t.c.user_id)
        )

        count_sub = base.with_only_columns(t.c.user_id).subquery()
        total = (await self._session.execute(select(func.count()).select_from(count_sub))).scalar_one()

        data_stmt = base.order_by(func.max(t.c.started_at).desc()).offset(offset).limit(limit)
        rows = (await self._session.execute(data_stmt)).all()
        return list(rows), total

    # -- Filter helpers --------------------------------------------------------

    @staticmethod
    def _apply_trace_filters(
        stmt: Any,
        t: Any,
        *,
        session_id: str | None = None,
        status: TraceStatus | None = None,
        user_id: str | None = None,
        tags: list[str] | None = None,
        name: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
    ) -> Any:
        if session_id is not None:
            stmt = stmt.where(t.c.session_id == session_id)
        if status is not None:
            stmt = stmt.where(t.c.status == status.value)
        if user_id is not None:
            stmt = stmt.where(t.c.user_id == user_id)
        if tags:
            stmt = stmt.where(t.c.tags.overlap(tags))
        if name:
            stmt = stmt.where(t.c.name.ilike(f"%{_escape_like(name)}%"))
        if started_after is not None:
            stmt = stmt.where(t.c.started_at >= started_after)
        if started_before is not None:
            stmt = stmt.where(t.c.started_at < started_before)
        return stmt

    @staticmethod
    def _resolve_sort_column(sort_by: TraceSortBy, t: Any, latency_expr: Any) -> Any:
        mapping = {
            TraceSortBy.STARTED_AT: t.c.started_at,
            TraceSortBy.ENDED_AT: t.c.ended_at,
            TraceSortBy.NAME: t.c.name,
            TraceSortBy.STATUS: t.c.status,
            TraceSortBy.LATENCY: latency_expr,
        }
        return mapping.get(sort_by, t.c.started_at)

    # -- Mappers ---------------------------------------------------------------

    @staticmethod
    def _to_span(row: SpanModel) -> Span:
        return Span(
            span_id=row.span_id,
            trace_id=row.trace_id,
            parent_span_id=row.parent_span_id,
            name=row.name,
            kind=SpanKind(row.kind),
            status=SpanStatusCode(row.status),
            input=row.input,
            output=row.output,
            model=row.model,
            token_usage=row.token_usage,
            metadata=row.metadata_,
            started_at=row.started_at,
            ended_at=row.ended_at,
            error=row.error,
            completion_start_time=row.completion_start_time,
            model_parameters=row.model_parameters,
            cost=row.cost,
        )

    @classmethod
    def _to_trace(cls, row: TraceModel, *, include_spans: bool = True) -> Trace:
        spans = [cls._to_span(s) for s in row.spans] if include_spans and row.spans else []
        return Trace(
            trace_id=row.trace_id,
            project_id=row.project_id,
            name=row.name,
            status=TraceStatus(row.status),
            input=row.input,
            output=row.output,
            metadata=row.metadata_,
            started_at=row.started_at,
            ended_at=row.ended_at,
            session_id=row.session_id,
            user_id=row.user_id,
            tags=row.tags,
            environment=row.environment,
            release=row.release,
            spans=spans,
        )

"""Indexed map projections, exact cohort queries, and true conversation adjacency."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import BigInteger, and_, cast, func, literal, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.miner.policy import LAYOUT_VERSION, Quality
from app.core.miner.views import POINT_LIMIT, STATUS, AuditLane, Selection, View, cursor, resume, tile_bytes
from app.infrastructure.db.models import (
    MinerAssessmentModel as A,
    MinerChangeModel as Change,
    MinerEvidenceModel as Binding,
    MinerFindingModel as F,
    MinerIssueModel as Issue,
    MinerPolicyModel as Miner,
    MinerTargetModel as T,
    TraceModel as Trace,
    TraceScoreModel as Score,
)
from app.infrastructure.db.repositories import miner_density_repo, miner_rollups_repo
from app.infrastructure.db.repositories.miner_repo import ERASURE_SHARD
from app.infrastructure.db.repositories.miner_telemetry_repo import project_ref
from app.infrastructure.redis.miner_cache import ProjectionCache
from app.logging import logger
from app.registry.constants import ScoreDataType, ScoreSource, ScoreStatus
from app.registry.exceptions import ConflictError, NotFoundError, ValidationError

NODE_COLUMNS = (
    T.id,
    T.trace_id,
    T.workflow,
    T.session_id,
    T.release,
    T.environment,
    T.source_at,
    T.quality,
    T.failed_mask,
    T.eligible_mask,
    T.primary_issue,
    T.reason,
)


def active_membership(issue):
    """Never count a historical finding retracted or superseded by a source change."""
    return (
        select(F.id)
        .correlate(T)
        .where(
            F.project_id == T.project_id,
            F.target_id == T.id,
            F.assessment_id == T.current_id,
            F.active.is_(True),
            F.issue_id == issue,
        )
        .exists()
    )


def polygon_filter(points):
    """Only normalized bounded integer coordinates reach PostgreSQL's polygon parser."""
    shape = "(" + ",".join(f"({int(x)},{int(y)})" for x, y in points) + ")"
    return func.point(T.x, T.y).bool_op("<@")(func.polygon(shape))


class MinerViews:
    """A single-use reader. Verify the projection watermark before returning any assembled page."""

    def __init__(self, db: AsyncSession, project: UUID, view: View, redis=None):
        self.db = db
        self.project = project
        self.view = view
        self.redis = redis
        self.require_current = False
        self.snapshot = ""
        self.version = 0
        self.polygon = None
        self.facets = False
        self._evidence: dict[int, tuple] = {}
        self._issue: tuple[UUID, int] | None = None
        self._opened_at = time.monotonic()
        self._tile_reads = self._tile_hits = 0

    def report_tiles(self, *, consistent: bool = False) -> None:
        """Report time to assemble and reauthorize a tile request or busy viewport."""
        if self._tile_reads:
            elapsed = round((time.monotonic() - self._opened_at) * 1000, 1)
            report = logger.warning if elapsed > 2000 else logger.info
            report(
                "miner_tile_health",
                project_ref=project_ref(self.project),
                tiles=self._tile_reads,
                cached=self._tile_hits,
                snapshot_read_ms=elapsed,
                viewport=consistent,
            )

    def observe(self, target: T) -> None:
        """Remember the exact source, assessment and classification used by a detail read."""
        self._evidence[target.id] = (
            target.generation,
            target.current_id,
            target.policy_version,
            target.quality,
            target.primary_issue,
            target.reason,
        )

    def observe_issue(self, issue: UUID, revision: int) -> None:
        """Bind an investigation response to its requested review and grouping revision."""
        self._issue = issue, revision

    async def verify_observations(self) -> None:
        """Reject superseded evidence without requiring unrelated live projects to go quiet."""
        if self._evidence:
            rows = await self.db.execute(
                select(T.id, T.generation, T.current_id, T.policy_version, T.quality, T.primary_issue, T.reason).where(
                    T.project_id == self.project, T.id.in_(list(self._evidence))
                )
            )
            if {row[0]: tuple(row[1:]) for row in rows} != self._evidence:
                raise ConflictError("Evidence changed. Refresh this view.")
        if self._issue:
            issue, revision = self._issue
            current = await self.db.scalar(
                select(Issue.revision).where(Issue.project_id == self.project, Issue.id == issue)
            )
            if current != revision:
                raise ConflictError("Issue revision has changed.")

    async def clock(self) -> int:
        """Read a bounded number of sharded commit counters."""
        return int(
            await self.db.scalar(
                select(func.coalesce(func.sum(Change.version), 0)).where(Change.project_id == self.project)
            )
        )

    async def erasure_clock(self) -> int:
        """A change here always invalidates a delivered view, even under rapid ingestion."""
        return (
            await self.db.scalar(
                select(Change.version).where(Change.project_id == self.project, Change.shard == ERASURE_SHARD)
            )
        ) or 0

    async def open(self, expected: str | None = None):
        """Reject a changed filter, deletion, stale tile or expired selection before reading detail."""
        v = self.view
        if v.start and v.end and v.start >= v.end:
            raise ValidationError("Use a nonempty half-open time range.")
        self.facets = False
        self.version = await self.clock()
        self.snapshot = v.identifier(self.project, self.version)
        if expected is not None and self.snapshot != expected:
            raise ConflictError("Miner view has changed. Refresh the snapshot.")
        if v.selection:
            base = v.model_copy(update={"selection": None})
            raw = await self.redis.get(self._selection_key(v.selection))
            if not raw:
                raise ConflictError("Selection expired. Select nodes again.")
            area = json.loads(raw)
            # Only the outline can follow changes. Every view, page and tile
            # still has its own exact snapshot. Erasure expires both modes.
            if area["scope"] != await self._selection_scope(base, area["follow_updates"]):
                raise ConflictError("Selection expired. Select nodes again.")
            self.polygon = area["polygon"]
        return self

    async def verify(self) -> None:
        """Reject torn multi-statement reads when a publisher committed mid-request."""
        if self.version != await self.clock():
            raise ConflictError("Miner view has changed. Refresh the snapshot.")

    def filters(self, *, population: bool = False):
        """Keep numerator and comparison denominator on the same source cohort."""
        v = self.view
        clauses = [T.project_id == self.project, T.kind == v.kind]
        if v.start:
            clauses.append(T.source_at >= v.start)
        if v.end:
            clauses.append(T.source_at < v.end)
        if v.release is not None:
            clauses.append(T.release == v.release)
        if v.environment is not None:
            clauses.append(T.environment == v.environment)
        if v.workflow is not None:
            clauses.append(T.workflow == v.workflow)
        if v.policy_version is not None:
            clauses.append(T.policy_version == v.policy_version)
        if v.spec is not None or v.provider_revision is not None or v.adapter is not None:
            conditions = [A.project_id == self.project, A.target_id == T.id, A.id == T.current_id]
            if v.spec is not None:
                conditions.append(A.spec == v.spec)
            if v.provider_revision is not None:
                conditions.append(A.provider_revision == (v.provider_revision or None))
            if v.adapter is not None:
                conditions.append(A.adapter == v.adapter)
            clauses.append(select(A.id).correlate(T).where(*conditions).exists())
        if self.polygon:
            clauses.append(polygon_filter(self.polygon))
        if not population:
            if v.mask:
                clauses.append(T.failed_mask.bitwise_and(v.mask) == v.mask)
            if v.issue:
                clauses.append(active_membership(v.issue))
            if v.quality:
                clauses.append(T.quality == v.quality)
        return clauses

    async def overview(self) -> dict:
        """Exact counts by source time with explicit coverage and change identity."""
        (
            rows,
            releases,
            environments,
            (scorers, versions, overflow),
            checks,
            unassessed,
        ) = await miner_rollups_repo.read(self)
        counts = dict.fromkeys(STATUS, 0)
        trend = {}
        assessed = queued = 0
        last = oldest = None
        for when, quality, count, scans, latest, due, pending in rows:
            counts[quality] += count
            assessed += scans
            queued += pending
            if latest and (not last or latest > last):
                last = latest
            if due and (not oldest or due < oldest):
                oldest = due
            bucket = trend.setdefault(when.date().isoformat(), {"total": 0, "flagged": 0, "assessed": 0})
            bucket["total"] += count
            bucket["assessed"] += scans
            if quality == "flagged":
                bucket["flagged"] += count
        total = sum(counts.values())
        miner = await self.db.get(Miner, self.project)
        return dict(
            snapshot=self.snapshot,
            watermark=self.version,
            layout=LAYOUT_VERSION,
            policy_version=miner.policy_version if miner else 0,
            counts=counts,
            eligible=total,
            assessed=assessed,
            coverage=assessed / total if total else None,
            checks=checks,
            unassessed=unassessed,
            queued=queued,
            lag_seconds=max(0, int((datetime.now(UTC) - oldest).total_seconds())) if oldest else 0,
            last_scan=last,
            releases=releases,
            environments=environments,
            time_basis="source_at",
            scorers=scorers,
            scorers_truncated=overflow,
            trend=[{"date": d, "versions": versions.get(d, []), **v} for d, v in trend.items()],
        )

    async def tile(self, z: int, x: int, y: int) -> bytes:
        """Transmit individual nodes or exact outcome bins, never a population sample."""
        if not 0 <= z <= 12 or not (0 <= x < 2**z and 0 <= y < 2**z):
            raise ValidationError("Invalid map tile.")
        cache = ProjectionCache(self.redis, self.project, self.snapshot, f"tile/{z}/{x}/{y}")
        self._tile_reads += 1
        if (payload := await cache.get()) is not None:
            self._tile_hits += 1
            return payload
        size = 65536 >> z
        bounds = (x * size, y * size, (x + 1) * size, (y + 1) * size)
        where = self.filters()
        if z:
            where.extend([T.x >= bounds[0], T.y >= bounds[1], T.x < bounds[2], T.y < bounds[3]])
        # A world view with millions of points needs one full scan for the
        # histogram. Stop the density probe as soon as a raw tile is ruled out.
        probe = select(literal(1)).select_from(T).where(*where).limit(POINT_LIMIT + 1).subquery()
        aggregate = (await self.db.scalar(select(func.count()).select_from(probe))) > POINT_LIMIT
        family = Issue.family
        severe = Issue.features["success_claim"].as_boolean()
        if aggregate:
            bins = await miner_density_repo.histogram(self, where, z, max(1, size // 64))
            b = bins.c
            stmt = (
                select(b.x, b.y, func.sum(b.n), b.quality, b.failed_mask, literal(None), family, severe)
                .select_from(bins)
                .outerjoin(Issue, and_(Issue.project_id == self.project, Issue.id == b.primary_issue))
                .group_by(b.x, b.y, b.quality, b.failed_mask, family, severe)
                .order_by(b.x, b.y, b.quality, b.failed_mask, family, severe)
            )
        else:
            stmt = (
                select(T.x, T.y, T.id, T.quality, T.failed_mask, T.primary_issue, family, severe)
                .select_from(T)
                .outerjoin(Issue, and_(Issue.project_id == T.project_id, Issue.id == T.primary_issue))
                .where(*where)
                .order_by(T.id)
            )
        rows = (await self.db.execute(stmt)).all()
        total = sum(int(row[2]) for row in rows) if aggregate else len(rows)
        # Primary groups determine position and color. Keep other memberships
        # as sparse indices into these same points so hovering any issue can
        # highlight its real members without multiplying the node count.
        secondary = {}
        truncated = False
        if not aggregate and (positions := {row[2]: i for i, row in enumerate(rows) if row[5]}):
            limit = 32768
            others = (
                await self.db.execute(
                    select(F.issue_id, T.id)
                    .select_from(T)
                    .join(F, and_(F.project_id == T.project_id, F.target_id == T.id, F.assessment_id == T.current_id))
                    .where(*where, F.active.is_(True), F.issue_id != T.primary_issue)
                    .order_by(F.issue_id, T.id)
                    .limit(limit + 1)
                )
            ).all()
            truncated = len(others) > limit
            for issue, target in others[:limit]:
                if target in positions:
                    secondary.setdefault(str(issue), []).append(positions[target])
        payload = tile_bytes(
            rows,
            snapshot=self.snapshot,
            aggregate=aggregate,
            bounds=bounds,
            total=total,
            secondary=secondary,
            secondary_truncated=truncated,
        )
        await cache.put(payload)
        return payload

    def _selection_key(self, handle: UUID) -> str:
        return f"pp:miner:{self.project}:area-v2:{handle}"

    async def _selection_scope(self, view: View, follow: bool) -> str:
        # Disjoint version spaces prevent confusion between a strict snapshot
        # and a live polygon, even before a project has had any deletions.
        version = -1 - await self.erasure_clock() if follow else self.version
        return view.identifier(self.project, version)

    async def select_area(self, body: Selection, key: str) -> dict:
        """Count one snapshot and remember the outline for two minutes, without caching member IDs."""
        self.require_current = not body.follow_updates
        if self.view.selection or (self.require_current and body.snapshot != self.snapshot):
            raise ConflictError("A current unselected view is required.")
        rows = (
            await self.db.execute(
                select(T.quality, func.count())
                .where(*self.filters(), polygon_filter(body.polygon))
                .group_by(T.quality)
            )
        ).all()
        handle = uuid5(self.project, f"area:{key}")
        cache_key = self._selection_key(handle)
        receipt = {
            "handle": str(handle),
            "snapshot": self.snapshot,
            "total": sum(n for _, n in rows),
            "counts": dict(rows),
            "follow_updates": body.follow_updates,
            "expires_in": 120,
        }
        outline = {
            "scope": await self._selection_scope(self.view, body.follow_updates),
            "follow_updates": body.follow_updates,
            "polygon": [list(point) for point in body.polygon],
        }
        if await self.redis.set(cache_key, json.dumps({**outline, "receipt": receipt}), ex=120, nx=True):
            return receipt
        # Replay the original counts without extending the lifetime. Changing
        # filters, mode, shape or deletion epoch requires a fresh key.
        raw = await self.redis.get(cache_key)
        stored = json.loads(raw) if raw else {}
        if any(stored.get(k) != v for k, v in outline.items()):
            raise ConflictError("Selection key already used.")
        return stored["receipt"]

    async def audit(self, lane: AuditLane, seed: int, limit: int) -> dict:
        """Rank only current authorized IDs. Fetch the selected summaries in one statement."""
        candidate = select(T.id).where(*self.filters())
        if lane in ("passed", "uncertain"):
            candidate = candidate.where(T.quality == lane, T.current_id.is_not(None))
        elif lane == "diagnostics":
            # Keep observations outside the inbox in view. Never open raw span content.
            candidate = candidate.outerjoin(
                Binding,
                and_(
                    Binding.project_id == T.project_id,
                    Binding.target_id == T.id,
                    Binding.assessment_id == T.current_id,
                    Binding.generation == T.generation,
                ),
            ).where(
                T.quality.in_([Quality.PASSED, Quality.UNCERTAIN, Quality.UNAVAILABLE]),
                (func.jsonb_array_length(Binding.diagnostics) > 0)
                | (func.jsonb_array_length(T.local_evidence["diagnostics"]) > 0),
            )
        elif lane == "outcome":
            if self.view.kind != "trace":
                raise ValidationError("Recorded trace outcomes require trace mode.")
            # Only this explicit opt-in signal has agreed polarity. Pick the
            # newest successful external observation before testing its value.
            latest = (
                select(Score.trace_id, Score.value)
                .where(
                    Score.project_id == self.project,
                    Score.name == "miner.outcome",
                    Score.data_type == ScoreDataType.BOOLEAN,
                    Score.status == ScoreStatus.SUCCESS,
                    Score.source.in_([ScoreSource.ANNOTATION, ScoreSource.PROGRAMMATIC]),
                )
                .distinct(Score.trace_id)
                .order_by(Score.trace_id, Score.updated_at.desc(), Score.id.desc())
                .subquery()
            )
            candidate = candidate.join(latest, latest.c.trace_id == T.trace_id).where(
                T.quality == Quality.PASSED, T.current_id.is_not(None), func.lower(latest.c.value) == "false"
            )

        # A single bounded request, no cursor and no replacement. A seed
        # ranks each target independently of quality and arrival order.
        rank = func.hashint8extended(T.id, cast(seed, BigInteger))
        # A full-population WindowAgg can spill almost a million IDs to disk
        # before the top-N sort. For the three simple lanes a separate count
        # in the same statement can scan in parallel and preserve the snapshot.
        # Keep expensive diagnostic and outcome joins to one traversal.
        count = func.count().over()
        if lane in ("population", "passed", "uncertain") and not self.view.narrowed:
            count = (
                candidate.with_only_columns(func.count(), maintain_column_froms=True).correlate(None).scalar_subquery()
            )
        sample = (
            candidate.add_columns(count.label("population"), rank.label("rank"))
            .order_by(rank, T.id)
            .limit(limit)
            .subquery()
        )
        rows = (
            (
                await self.db.execute(
                    select(*NODE_COLUMNS, T.generation, T.current_id, sample.c.population)
                    .join(sample, sample.c.id == T.id)
                    .where(T.project_id == self.project)
                    .order_by(sample.c.rank, T.id)
                )
            )
            .mappings()
            .all()
        )
        population = rows[0]["population"] if rows else 0
        members = [(r["id"], r["generation"], r["current_id"]) for r in rows]
        stamp = [self.snapshot, lane, seed, limit, population, members]
        return {
            "snapshot": self.snapshot,
            "sample_id": hashlib.sha256(json.dumps(stamp).encode()).hexdigest()[:32],
            "seed": seed,
            "lane": lane,
            "population": population,
            "inclusion_probability": len(rows) / population if population else None,
            "items": [{k: r[k] for k in r if k not in ("population", "current_id", "generation")} for r in rows],
        }

    async def nodes(self, limit: int, after: str | None = None, issue: UUID | None = None) -> dict:
        """Keyset-paged accessible alternative under the identical filter state."""
        scope = self.snapshot + str(issue or "")
        seek = resume(after, scope, 2)
        stmt = select(*NODE_COLUMNS).where(*self.filters())
        if issue:
            stmt = stmt.where(active_membership(issue))
        if seek:
            try:
                when = datetime.fromisoformat(seek[0])
                if when.tzinfo is None or type(seek[1]) is not int or not 0 < seek[1] < 2**63:
                    raise ValueError
                stmt = stmt.where(tuple_(T.source_at, T.id) < (when, seek[1]))
            except (ValueError, TypeError):
                raise ValidationError("Invalid member cursor.") from None
        rows = (
            (await self.db.execute(stmt.order_by(T.source_at.desc(), T.id.desc()).limit(limit + 1))).mappings().all()
        )
        next_key = (
            cursor(scope, rows[limit - 1]["source_at"].isoformat(), rows[limit - 1]["id"])
            if len(rows) > limit
            else None
        )
        return {"items": [dict(r) for r in rows[:limit]], "cursor": next_key, "snapshot": self.snapshot}

    async def links(
        self, *, limit: int, after: str | None, focus: int | None, bounds: tuple[int, int, int, int]
    ) -> dict:
        """Build adjacency from the full authorized project before joining filtered endpoints."""
        if self.view.kind != "trace":
            raise ValidationError("Session links require trace mode.")
        x0, y0, x1, y1 = bounds
        if not 0 <= x0 < x1 <= 65536 or not 0 <= y0 < y1 <= 65536:
            raise ValidationError("Invalid viewport.")
        cache = ProjectionCache(
            self.redis if not focus and not after else None, self.project, self.snapshot, f"links/{bounds}/{limit}"
        )
        if cached := await cache.get():
            return json.loads(cached)
        scope = self.snapshot + str([focus, bounds])
        seek = resume(after, scope, 1)
        if seek and (type(seek[0]) is not int or not 0 < seek[0] < 2**63):
            raise ValidationError("Invalid edge cursor.")
        visible = select(T.id, T.trace_id, T.session_id, T.x, T.y).where(
            *self.filters(), T.session_id.is_not(None), T.x >= x0, T.x < x1, T.y >= y0, T.y < y1
        )
        if focus is not None:
            selected = (
                await self.db.execute(select(T.session_id).where(*self.filters(), T.id == focus))
            ).one_or_none()
            if not selected:
                raise NotFoundError()
            if not selected.session_id:
                return {
                    "edges": [],
                    "truncated": False,
                    "cursor": None,
                    "snapshot": self.snapshot,
                    "visible_segments": 0,
                    "budget": limit,
                }
            visible = visible.where(T.session_id == selected.session_id)
        # Bound candidate work before loading timelines. Only the source end is
        # paginated. A neighbor across a page boundary is still a valid endpoint.
        destination = visible.subquery("destination")
        if seek:
            visible = visible.where(T.id > seek[0])
        budget = min(16000, max(128, limit * 2))
        sources = visible.order_by(T.id).limit(budget + 1).cte("sources")
        sessions = select(sources.c.session_id).distinct().cte("session_keys")

        # Each lateral lookup uses (project_id, session_id). Partitioning by the
        # requested keys *after* the lead would scan the project's entire history.
        # Compute both chronology and ambiguity over ALL authorized turns before
        # the viewport join. Never skip a hidden middle turn.
        order = [Trace.started_at, Trace.trace_id]

        def consistent(column):
            # min/max ignore NULL. Mixing anonymous and attributed activity
            # is ambiguous even if every known value agrees.
            return and_(
                func.min(column).over().is_not_distinct_from(func.max(column).over()),
                func.count(column).over().in_([0, func.count().over()]),
            )

        turns = (
            select(
                Trace.trace_id,
                Trace.started_at,
                Trace.ended_at,
                func.lead(Trace.trace_id).over(order_by=order).label("next_id"),
                func.lead(Trace.started_at).over(order_by=order).label("next_time"),
                func.row_number().over(order_by=order).label("turn"),
                consistent(Trace.user_id).label("same_user"),
                consistent(Trace.environment).label("same_environment"),
            )
            .where(Trace.project_id == self.project, Trace.session_id == sessions.c.session_id)
            .correlate(sessions)
            .lateral("turns")
        )
        ordered = select(turns).select_from(sessions.join(turns, true())).cte("ordered")
        stmt = (
            select(
                sources.c.id,
                destination.c.id,
                ordered.c.turn,
                ordered.c.started_at,
                ordered.c.next_time,
                ordered.c.ended_at,
            )
            .select_from(
                sources.outerjoin(
                    ordered,
                    and_(sources.c.trace_id == ordered.c.trace_id, ordered.c.same_user, ordered.c.same_environment),
                ).outerjoin(destination, destination.c.trace_id == ordered.c.next_id)
            )
            .order_by(sources.c.id)
        )
        rows = (await self.db.execute(stmt)).all()
        edges = []
        scanned = 0
        for a, b, turn, start, nxt, end in rows[:budget]:
            if b is not None:
                if len(edges) == limit:
                    break
                edges.append(
                    [
                        a,
                        b,
                        turn,
                        round((nxt - start).total_seconds() * 1000),
                        bool(nxt == start or (end and end > nxt)),
                    ]
                )
            scanned += 1
        more = scanned < len(rows)
        result = {
            "edges": edges,
            "truncated": more,
            "cursor": cursor(scope, rows[scanned - 1][0]) if more else None,
            "snapshot": self.snapshot,
            "visible_segments": len(edges),
            "budget": limit,
        }
        if cache.client is not None:
            await cache.put(json.dumps(result, separators=(",", ":")).encode())
        return result

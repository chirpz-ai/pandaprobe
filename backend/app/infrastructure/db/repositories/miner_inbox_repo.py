"""Exact, bounded issue and coverage rollups for the ranked inbox.

The unit of aggregation is one UTC hour. Each target belongs to one hour.
Only an intact, completely covered hour can replace its raw contributions.
Large or highly diverse hours always fall back to indexed SQL.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    BigInteger,
    DateTime,
    Float,
    Integer,
    String,
    Uuid,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.core.evals.metrics.system_one.metric import METRIC_BITS
from app.core.miner.views import InboxLane
from app.infrastructure.db.models import (
    MinerFindingModel as F,
    MinerIssueModel as Issue,
    MinerReviewModel as Review,
    MinerRollupModel as R,
    MinerTargetModel as T,
)
from app.infrastructure.db.repositories import miner_facets_repo, miner_rollups_repo as hours

# Per-hour limits keep even pathological workflows (one new name per user)
# from duplicating an unbounded number of names or issue IDs into the cache.
MAX_GROUPS = 96
COHORT = dict(
    workflow=String,
    environment=String,
    population=BigInteger,
    min_version=Integer,
    max_version=Integer,
    **{name: BigInteger for name in METRIC_BITS},
)
MEMBERSHIP = dict(
    issue_id=Uuid,
    workflow=String,
    environment=String,
    affected=BigInteger,
    severity=Integer,
    first_at=DateTime(timezone=True),
    last_at=DateTime(timezone=True),
    example=BigInteger,
    localized=BigInteger,
)


def aggregates(population, members):
    """Compute both kinds of raw contributions under the exact same view predicates."""
    hour = func.date_trunc("hour", T.source_at, "UTC").label("bucket")
    cohort = (
        select(
            hour,
            T.workflow,
            T.environment,
            func.count().label("population"),
            func.min(T.policy_version).label("min_version"),
            func.max(T.policy_version).label("max_version"),
            *(
                func.count().filter(T.eligible_mask.bitwise_and(bit) != 0).label(name)
                for name, bit in METRIC_BITS.items()
            ),
        )
        .where(*population)
        .group_by(hour, T.workflow, T.environment)
    )
    localized = and_(
        func.jsonb_array_length(F.handles) > 0,
        or_(F.features["operation"].astext != "", F.features["error"].astext != ""),
    )
    membership = (
        select(
            hour,
            F.issue_id,
            T.workflow,
            T.environment,
            func.count(func.distinct(T.id)).label("affected"),
            func.max(F.severity).label("severity"),
            func.min(T.source_at).label("first_at"),
            func.max(T.source_at).label("last_at"),
            func.min(T.id).label("example"),
            func.count(func.distinct(T.id)).filter(localized).label("localized"),
        )
        .select_from(T)
        .join(F, and_(T.project_id == F.project_id, T.current_id == F.assessment_id, T.id == F.target_id))
        .where(*members, F.active.is_(True))
        .group_by(hour, F.issue_id, T.workflow, T.environment)
    )
    return cohort, membership


async def materialize(db, where, data):
    """Persist small groups only. An overflow tombstones the hour for both queries."""
    for name, stmt in zip(("cohorts", "members"), aggregates(where, where), strict=True):
        raw = stmt.subquery()
        numbered = select(raw, func.row_number().over(partition_by=raw.c.bucket).label("ordinal")).subquery()
        rows = await db.execute(select(numbered).where(numbered.c.ordinal <= MAX_GROUPS + 1))
        for row in rows.mappings():
            if row["bucket"] not in data:
                continue
            entry = data[row["bucket"]]
            if row["ordinal"] > MAX_GROUPS:
                entry["overflow"] = True
            else:
                entry[name].append(
                    {
                        k: (
                            v.astimezone(UTC).isoformat()
                            if isinstance(v, datetime)
                            else str(v)
                            if k == "issue_id"
                            else v
                        )
                        for k, v in row.items()
                        if k not in ("bucket", "ordinal")
                    }
                )
    for entry in data.values():
        if entry.get("overflow"):
            entry["members"] = []
            entry["cohorts"] = []


async def _filtered(reader, issue_id):
    """Reuse summarized rows for common filtered inboxes with exact denominators."""
    view = reader.view
    if view.selection or (view.issue and view.issue != issue_id):
        # Co-memberships across two distinct groups need target identity.
        return None
    cells = await miner_facets_repo.read(reader)
    if cells is None:
        return None
    cohort = {}
    members = {}
    for at, group in cells.items():
        for row in group:
            if not row.matches(view, population=True):
                continue
            key = (at, row.workflow, row.environment)
            if row.issue is None:
                rec = cohort.setdefault(
                    key,
                    dict(
                        bucket=at.isoformat(),
                        workflow=row.workflow,
                        environment=row.environment,
                        min_version=row.policy_version,
                        max_version=row.policy_version,
                        population=0,
                        **dict.fromkeys(METRIC_BITS, 0),
                    ),
                )
                rec["population"] += row.n
                rec["min_version"] = min(rec["min_version"], row.policy_version)
                rec["max_version"] = max(rec["max_version"], row.policy_version)
                for name, bit in METRIC_BITS.items():
                    if row.eligible_mask & bit:
                        rec[name] += row.n
            elif (not issue_id or row.issue == str(issue_id)) and row.matches(view):
                rec = members.setdefault(
                    (*key, row.issue),
                    dict(
                        bucket=at.isoformat(),
                        workflow=row.workflow,
                        environment=row.environment,
                        issue_id=row.issue,
                        affected=0,
                        severity=0,
                        localized=0,
                        first_at=row.first,
                        last_at=row.last,
                        example=row.example,
                    ),
                )
                rec["affected"] += row.n
                rec["localized"] += row.localized
                rec["first_at"] = min(rec["first_at"], row.first)
                rec["last_at"] = max(rec["last_at"], row.last)
                rec["severity"] = max(rec["severity"], row.severity)
                rec["example"] = min(rec["example"], row.example)
    if len(cohort) + len(members) > 4096:
        return None

    def projected(values, schema):
        rows = (
            func.jsonb_to_recordset(literal(list(values.values()), type_=JSONB))
            .table_valued(column("bucket", DateTime(timezone=True)), *(column(n, t) for n, t in schema.items()))
            .render_derived(with_types=True)
        )
        return select(*rows.c).subquery()

    return projected(cohort, COHORT), projected(members, MEMBERSHIP)


async def contributions(reader, issue_id=None):
    """Union complete materialized hours with exact source aggregates for every gap."""
    v = reader.view
    raw = aggregates(reader.filters(population=True), reader.filters())
    if v.narrowed:
        projected = await _filtered(reader, issue_id)
        return projected if projected is not None else tuple(stmt.subquery() for stmt in raw)
    where = [
        R.project_id == reader.project,
        R.kind == v.kind,
        R.dirty.is_(False),
        R.counts["v"].as_integer() == hours.FORMAT,
        R.counts["overflow"].as_boolean().is_not(True),
    ]
    if v.start:
        where.append(R.bucket >= v.start)
    if v.end:
        where.append(R.bucket <= v.end - hours.HOUR)
    clean = {b: True for b in await reader.db.scalars(select(R.bucket).where(*where).order_by(R.bucket))}
    gaps = hours.uncovered(v.start, v.end, clean)
    if not clean:
        return tuple(stmt.subquery() for stmt in raw)

    def union(stmt, key, schema):
        rows = (
            func.jsonb_to_recordset(R.counts[key])
            .table_valued(*(column(n, t) for n, t in schema.items()))
            .render_derived(with_types=True)
        )
        saved = select(R.bucket, *rows.c).select_from(R).join(rows, true()).where(*where)
        if gaps:
            # A maintenance transaction can repair a previously dirty hour
            # during this request. Exclude those ranges on the saved side too.
            saved = saved.where(~hours.ranges(gaps, R.bucket))
            saved = saved.union_all(stmt.where(hours.ranges(gaps)))
        return saved.subquery()

    return union(raw[0], "cohorts", COHORT), union(raw[1], "members", MEMBERSHIP)


async def ranking(reader, issue_id=None, lane: InboxLane = "active"):
    """Rank by distinct incidence, severe symptoms, corroboration and recent excess.

    Compare two adjacent complete windows of source time within the same project,
    workflow, environment, check and policy generation. This is an inbox signal.
    Release comparisons additionally require the specific scorer in issue detail.
    """
    cohort, members = await contributions(reader, issue_id)
    v = reader.view
    end = v.end or await reader.db.scalar(
        select(T.source_at)
        .where(T.project_id == reader.project, T.kind == v.kind)
        .order_by(T.source_at.desc())
        .limit(1)
    )
    stop = (end or datetime.now(UTC)).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    length = 24 if not v.start or stop - v.start >= timedelta(hours=48) else 6
    middle = stop - timedelta(hours=length)
    beginning = middle - timedelta(hours=length)

    def periods(value, bucket, name):
        return [
            func.sum(value).label(name),
            func.coalesce(func.sum(value).filter(bucket >= middle, bucket < stop), 0).label(name + "_recent"),
            func.coalesce(func.sum(value).filter(bucket >= beginning, bucket < middle), 0).label(name + "_prior"),
        ]

    c = cohort.c
    counts = (
        select(
            c.workflow,
            c.environment,
            func.sum(c.population).label("population"),
            func.min(c.min_version).label("min_v"),
            func.max(c.max_version).label("max_v"),
            *(expr for metric in METRIC_BITS for expr in periods(c[metric], c.bucket, metric)),
        )
        .group_by(c.workflow, c.environment)
        .subquery()
    )
    m = members.c
    stats = select(
        m.issue_id,
        m.workflow,
        m.environment,
        func.max(m.severity).label("severity"),
        func.min(m.first_at).label("first_seen"),
        func.max(m.last_at).label("last_seen"),
        func.min(m.example).label("example"),
        func.sum(m.localized).label("localized"),
        *periods(m.affected, m.bucket, "affected"),
    ).group_by(m.issue_id, m.workflow, m.environment)
    if issue_id:
        stats = stats.where(m.issue_id == issue_id)
    summaries = stats.subquery()
    s = summaries.c
    p = counts.c

    def eligible(suffix=""):
        return case({k: p[k + suffix] for k in METRIC_BITS}, value=Issue.family, else_=0)

    recent = eligible("_recent")
    prior = eligible("_prior")
    comparable = and_(p.min_v == p.max_v, recent >= 10, prior >= 10, literal(not v.start or v.start <= beginning))
    excess = case(
        (
            comparable,
            func.greatest(0, s.affected_recent - cast(recent, Float) * s.affected_prior / func.nullif(prior, 0)),
        )
    )
    # A severe singleton remains visible. Weak singletons stay inspectable but
    # cannot crowd repeated, supported problems out of the default inbox.
    impact = (
        s.affected * s.severity
        + s.localized
        + case((s.severity == 3, 25), else_=0)
        + case((Issue.status.in_(["confirmed", "reopened"]), 15), else_=0)
        + func.round(func.coalesce(excess, 0)) * 2
    )
    # Cool down acknowledged, non-severe findings for one source day. A
    # newer incident breaks the cooldown immediately. Use the fixed end of
    # this snapshot, so pagination does not change as wall time advances.
    acknowledged = (
        select(Review.id)
        .where(
            Review.project_id == reader.project,
            Review.issue_id == Issue.id,
            Review.action == "investigating",
            Review.created_at >= stop - timedelta(hours=24),
            Review.created_at >= s.last_seen,
        )
        .exists()
    )
    rank = cast(
        case(
            (Issue.status.in_(["muted", "dismissed", "resolved"]), 0),
            (and_(s.affected < 2, s.severity < 3, Issue.status == "new"), 1),
            (
                and_(Issue.status == "investigating", s.severity < 3, acknowledged),
                func.greatest(1, func.floor(impact / 2)),
            ),
            else_=impact,
        ),
        BigInteger,
    ).label("rank")
    stmt = (
        select(
            Issue,
            summaries,
            p.population,
            eligible().label("eligible"),
            rank,
            recent.label("eligible_recent"),
            prior.label("eligible_prior"),
            excess.label("excess"),
            literal(length).label("window_hours"),
            literal(stop).label("window_end"),
        )
        .select_from(summaries)
        .join(Issue, and_(Issue.project_id == reader.project, Issue.id == s.issue_id))
        .join(counts, and_(p.workflow == s.workflow, p.environment.is_not_distinct_from(s.environment)))
        .where(Issue.merged_into.is_(None))
    )
    # Apply the lane after counting all members, before pagination. Do not
    # change the map population or the denominator of any issue.
    if not issue_id and lane != "all":
        quiet = Issue.status.in_(("muted", "dismissed", "resolved"))
        stmt = stmt.where(quiet if lane == "quiet" else ~quiet)
        if lane == "severe":
            stmt = stmt.where(s.severity == 3)
        elif lane == "singletons":
            stmt = stmt.where(s.severity == 3, s.affected == 1)
        elif lane == "unclassified":
            stmt = stmt.where(Issue.features["operation"].astext == "", Issue.features["error"].astext == "")
        elif lane == "reviewing":
            stmt = stmt.where(Issue.status.in_(("investigating", "mitigated", "awaiting_verification", "reopened")))
    return stmt, rank

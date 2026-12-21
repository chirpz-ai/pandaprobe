"""Bounded hourly breakouts for filtered views and like-for-like comparisons.

Rows describe disjoint populations. Each issue's sparse contributions are
stored separately, so one trace with multiple flags contributes exactly once
to the relevant denominators. Missing and overflowing hours use exact SQL.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import Float, Numeric, and_, cast, func, literal, select
from sqlalchemy.dialects.postgresql import array

from app.infrastructure.db.models import (
    MinerAssessmentModel as A,
    MinerFindingModel as F,
    MinerRollupModel as R,
    MinerTargetModel as T,
)
from app.infrastructure.db.repositories import miner_rollups_repo as hours

MAX_CELLS = 128
MAX_HOURS = 744
MAX_READ = 24000


class Cell(NamedTuple):
    """Compact positional wire format, versioned with the hourly projection."""

    workflow: str
    environment: str | None
    release: str | None
    quality: str
    eligible_mask: int
    failed_mask: int
    policy_version: int
    spec: str | None
    provider_revision: str | None
    adapter: str | None
    stratum: str | None
    loss: str | None
    issue: str | None
    n: int
    first: str
    last: str
    scanned: str | None
    oldest: str | None
    pending: int
    severity: int | None
    localized: int | None
    example: int | None
    central: list | None
    outlying: list | None
    severe: list | None

    def matches(self, v, *, population=False):
        """Mirror MinerViews.filters, leaving label filters out of comparison denominators."""
        return (
            (v.workflow is None or self.workflow == v.workflow)
            and (v.environment is None or self.environment == v.environment)
            and (v.release is None or self.release == v.release)
            and (v.policy_version is None or self.policy_version == v.policy_version)
            and (v.spec is None or self.spec == v.spec)
            and (
                v.provider_revision is None or (self.spec and self.provider_revision == (v.provider_revision or None))
            )
            and (v.adapter is None or self.adapter == v.adapter)
            and (
                population
                or (
                    (not v.quality or self.quality == v.quality)
                    and (not v.metric or self.failed_mask & v.mask == v.mask)
                )
            )
        )


def _query(where, members: bool):
    bucket = func.date_trunc("hour", T.source_at, "UTC")
    dimensions = [
        bucket,
        T.workflow,
        T.environment,
        T.release,
        T.quality,
        T.eligible_mask,
        T.failed_mask,
        T.policy_version,
        A.spec,
        A.provider_revision,
        A.adapter,
        T.local_evidence["stratum"].astext,
        T.reason,
    ]
    if members:
        dimensions.append(F.issue_id)
    n = func.count()
    # One active membership per target, metric and issue. Keep a distinct
    # count even if a future grouping version unites several metric families.
    if members:
        n = func.count(func.distinct(T.id))
    stats = [
        n,
        func.min(T.source_at),
        func.max(T.source_at),
        func.max(T.last_scan),
        func.min(T.due_at),
        func.count().filter(T.due_at.is_not(None)),
    ]
    if members:
        localized = and_(
            func.jsonb_array_length(F.handles) > 0,
            (F.features["operation"].astext != "") | (F.features["error"].astext != ""),
        )
        # Lexicographic min/max are bounded reductions. A numeric key holds
        # both REAL scores and 64-bit IDs without converting IDs to floats.
        position = array([cast(cast(func.coalesce(F.distance, 2.0), Float), Numeric), T.id])
        priority = array([cast(F.severity, Numeric), func.extract("epoch", T.source_at) * 1000000, -T.id])
        stats.extend(
            [
                func.max(F.severity),
                func.count(func.distinct(T.id)).filter(localized),
                func.min(T.id),
                func.min(position),
                func.max(position),
                func.max(priority),
            ]
        )
    else:
        stats.insert(0, literal(None))
        stats.extend([literal(None)] * 6)
    row_number = func.row_number().over(partition_by=bucket)
    stmt = (
        select(*dimensions, *stats, row_number.label("ord"))
        .select_from(T)
        .outerjoin(A, and_(A.project_id == T.project_id, A.target_id == T.id, A.id == T.current_id))
    )
    if members:
        stmt = stmt.join(
            F,
            and_(
                F.project_id == T.project_id, F.target_id == T.id, F.assessment_id == T.current_id, F.active.is_(True)
            ),
        )
    grouped = stmt.where(*where).group_by(*dimensions).subquery()
    return select(grouped).where(grouped.c.ord <= MAX_CELLS + 1)


def _serialize(row):
    values = [
        value.astimezone(UTC).isoformat(timespec="microseconds")
        if isinstance(value, datetime)
        else [float(v) if i == 0 else int(v) for i, v in enumerate(value)]
        if isinstance(value, list)
        else str(value)
        if isinstance(value, UUID)
        else value
        for value in row[1:-1]
    ]
    values[Cell._fields.index("loss")] = hours.loss(row.reason, row.quality)
    return values


async def materialize(db, where, data):
    """Drop an entire oversized hour, never its least frequent observations."""
    for members in (False, True):
        for row in await db.execute(_query(where, members)):
            if row[0] not in data:
                continue
            entry = data[row[0]]
            if row.ord > MAX_CELLS:
                entry["cells"] = None
            elif entry.get("cells") is not None:
                entry["cells"].append(_serialize(row))


async def _read(reader):
    """Return exact cells by hour. Keep memory bounded for arbitrary time windows."""
    v = reader.view
    if v.selection:
        return None
    start, end = v.start, v.end
    where = [
        R.project_id == reader.project,
        R.kind == v.kind,
        R.dirty.is_(False),
        R.counts["v"].as_integer() == hours.FORMAT,
    ]
    if start:
        where.append(R.bucket >= start)
    if end:
        where.append(R.bucket <= end - hours.HOUR)
    counts = R.counts["cells"]
    # Check byte-independent row bounds before transferring potentially
    # high-cardinality workflow names. Narrow ranges use only their own rows.
    rows = await reader.db.execute(
        select(R.bucket, func.jsonb_array_length(counts))
        .where(*where, func.jsonb_typeof(counts) == "array")
        .order_by(R.bucket)
        .limit(MAX_HOURS + 1)
    )
    clean = dict(rows.all())
    volume = sum(clean.values())
    if not clean or len(clean) > MAX_HOURS or volume > MAX_READ:
        return None
    gaps = hours.uncovered(start, end, clean)
    if not clean:
        return None
    # A changed source invalidates the entire response via reader.verify.
    # A concurrent repair without a source change may only fill a gap.
    data = defaultdict(list)
    entries = await reader.db.execute(select(R.bucket, counts).where(*where, R.bucket.in_(clean)))
    for at, values in entries:
        if values is None:
            return None
        data[at] = [Cell(*row) for row in values]
    if len(data) != len(clean):
        return None
    if gaps:
        raw = [T.project_id == reader.project, T.kind == v.kind, hours.ranges(gaps)]
        # Avoid a costly join when the two outer tails have no data.
        if await reader.db.scalar(select(T.id).where(*raw).limit(1)):
            for members in (False, True):
                for row in await reader.db.execute(_query(raw, members).limit(MAX_READ - volume + 1)):
                    volume += 1
                    if volume > MAX_READ or row.ord > MAX_CELLS:
                        return None
                    data[row[0]].append(Cell(*_serialize(row)))
                    if len(data) > MAX_HOURS:
                        return None
    return data


async def read(reader):
    """Reuse cells only for this short, snapshot-fenced request."""
    if reader.facets is False:
        reader.facets = await _read(reader)
    return reader.facets


async def examples(reader, issue):
    """Select real examples with the original tie breakers, even on filtered pages."""
    if reader.view.issue and issue != reader.view.issue:
        return None
    cells = await read(reader)
    if cells is None:
        return None
    rows = [c for group in cells.values() for c in group if c.issue == str(issue) and c.matches(reader.view)]
    if not rows:
        return None
    return (min(c.central for c in rows)[1], -max(c.severe for c in rows)[2], max(c.outlying for c in rows)[1])


async def filtered(reader):
    """Use the disjoint cells to reconstruct exact status and scorer totals."""
    v = reader.view
    cells = await read(reader)
    if cells is None:
        return None
    wanted = str(v.issue) if v.issue else None
    result = defaultdict(hours.empty)
    for at, group in cells.items():
        versions = defaultdict(int)
        last = {}
        for row in group:
            if row.issue != wanted or not row.matches(v):
                continue
            hours.coverage(
                result[at],
                row.eligible_mask,
                row.failed_mask,
                row.n if row.spec else 0,
                0 if row.spec else row.n,
                row.loss,
            )
            result[at]["stats"].append(
                [row.quality, row.n, row.n if row.spec else 0, row.scanned, row.oldest, row.pending]
            )
            if row.spec:
                key = (row.spec, row.provider_revision, row.adapter, row.policy_version)
                versions[key] += row.n
                last[key] = max(row.last, last.get(key, ""))
        if versions:
            labels = sorted(versions, key=lambda k: (last[k], k[0], k[1] or "", k[2], k[3]), reverse=True)
            result[at]["versions"] = [[*key, versions[key], last[key]] for key in labels[:65]]
    return result

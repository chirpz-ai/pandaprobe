"""Reuse exact closed-hour map counts across nearby snapshots of an active project.

Keep issue IDs in the intermediate result. A different representative can
change its severity during a merge or deletion in a different hour. Resolve
the current family and severity only after adding the live contributions.
"""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, Integer, SmallInteger, Text, Uuid, cast, column, func, literal, select
from sqlalchemy.dialects.postgresql import JSON

from app.core.miner.policy import LAYOUT_VERSION
from app.infrastructure.db.models import MinerRollupModel as Rollup, MinerTargetModel as Target
from app.infrastructure.db.repositories import miner_rollups_repo as hours
from app.infrastructure.redis.miner_cache import ProjectionCache

if TYPE_CHECKING:
    from sqlalchemy.sql import Select

    from app.infrastructure.db.repositories.miner_views_repo import MinerViews

# Never turn a project with thousands of independent issues into an
# unbounded cache fill. Other requests continue to use the direct SQL path.
MAX_BINS = 12_000
MAX_HOURS = 31 * 24
_DIRECT = b"direct"


def counts(where: list, step: int) -> Select:
    """Keep the same 64-by-64 grid and quality masks at every zoom level."""
    x = Target.x.op("/")(step) * step + step // 2
    y = Target.y.op("/")(step) * step + step // 2
    return (
        select(
            x.label("x"),
            y.label("y"),
            Target.quality,
            Target.failed_mask,
            Target.primary_issue,
            func.count().label("n"),
        )
        .where(*where)
        .group_by(x, y, Target.quality, Target.failed_mask, Target.primary_issue)
    )


async def _closed(reader: MinerViews):
    """Return exactly the sealed UTC hours and the half-open ranges still to calculate."""
    view = reader.view
    end = datetime.now(UTC)
    if view.end:
        end = min(end, view.end)
    stmt = select(Rollup.bucket, Rollup.counts["publication"].astext).where(
        Rollup.project_id == reader.project,
        Rollup.kind == view.kind,
        Rollup.bucket <= end - hours.HOUR,
        Rollup.format_version == hours.FORMAT,
        Rollup.dirty.is_(False),
    )
    if view.start:
        stmt = stmt.where(Rollup.bucket >= view.start)
    rows = await reader.db.execute(stmt.order_by(Rollup.bucket.desc()).limit(MAX_HOURS))
    clean = {at: stamp for at, stamp in reversed(rows.all()) if stamp}
    gaps = hours.uncovered(view.start, view.end, clean)
    if not clean:
        return None

    key = sha256(f"world-1/{LAYOUT_VERSION}/{view.kind}".encode())
    segments = []
    for at, stamp in clean.items():
        key.update(f"/{int(at.timestamp())}/{stamp}".encode())
        if segments and at == segments[-1][1]:
            segments[-1] = (segments[-1][0], at + hours.HOUR)
        else:
            segments.append((at, at + hours.HOUR))
    cache = ProjectionCache(reader.redis, reader.project, key.hexdigest(), "closed-density")
    return cache, segments, gaps


def _records(payload: bytes):
    """Pass bounded server-generated counts back as typed rows, never as SQL text."""
    data = (
        func.json_to_recordset(cast(literal(payload.decode(), Text), JSON))
        .table_valued(
            column("x", Integer),
            column("y", Integer),
            column("quality", Text),
            column("failed_mask", SmallInteger),
            column("primary_issue", Uuid),
            column("n", BigInteger),
        )
        .render_derived(with_types=True)
    )
    return select(data)


async def histogram(reader: MinerViews, where: list, z: int, step: int):
    """Reuse only immutable unfiltered world contributions. Always read the live edges."""
    direct = counts(where, step)
    if z or reader.view.narrowed or reader.redis is None:
        return direct.subquery()
    closed = await _closed(reader)
    if closed is None:
        return direct.subquery()
    cache, segments, gaps = closed
    payload = await cache.get()
    if payload == _DIRECT:
        return direct.subquery()
    if payload is None:
        grouped = counts([*where, hours.ranges(segments)], step).limit(MAX_BINS + 1).subquery()
        n, json_rows = (
            await reader.db.execute(
                select(func.count(), cast(func.json_agg(grouped.table_valued()), Text)).select_from(grouped)
            )
        ).one()
        payload = json_rows.encode() if n and n <= MAX_BINS else _DIRECT
        if payload == _DIRECT or len(payload) > cache.MAX_BYTES:
            # A high-cardinality project should pay for this probe once per
            # closed-hour revision, not on every incoming trace.
            await cache.put(_DIRECT)
            return direct.subquery()
        # HTTP assembly uses repeatable read. Also fence callers that own
        # an outer READ COMMITTED transaction and overlap another writer.
        if await reader.clock() == reader.version:
            await cache.put(payload)
    stable = _records(payload)
    if gaps:
        return stable.union_all(counts([*where, hours.ranges(gaps)], step)).subquery()
    return stable.subquery()

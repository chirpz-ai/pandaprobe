"""UTC projections. Dirty or partial hours always read through to current targets."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select, tuple_

from app.core.evals.metrics.system_one.metric import METRIC_BITS
from app.core.miner.health import loss_group
from app.infrastructure.db.models import (
    MinerAssessmentModel as A,
    MinerRollupModel as Rollup,
    MinerSpecModel as Spec,
    MinerTargetModel as T,
)

HOUR = timedelta(hours=1)
FORMAT = 9


def empty():
    """Bounded metadata per UTC hour. Counts remain the only authoritative denominator."""
    return {
        "v": FORMAT,
        "versions": [],
        "stats": [],
        "loss": {},
        "checks": {},
        "releases": {},
        "environments": {},
        "policies": {},
        "cohorts": [],
        "members": [],
        "cells": [],
    }


def uncovered(start, end, clean):
    """Complement of sorted full hours, using half-open indexable source ranges."""
    left = start
    gaps = []
    for bucket in clean:
        if left is None or left < bucket:
            gaps.append((left, bucket))
        left = bucket + HOUR
    if end is None or left is None or left < end:
        gaps.append((left, end))
    if len(gaps) > 32:
        # Many invalidations. Bound query plan complexity and read the source once.
        clean.clear()
        return [(start, end)]
    return gaps


def ranges(gaps, source=T.source_at):
    """Coalesce contiguous gaps before composing the source-time predicate."""
    predicates = []
    for start, end in gaps:
        if start is None and end is None:
            return True
        clauses = []
        if start is not None:
            clauses.append(source >= start)
        if end is not None:
            clauses.append(source < end)
        predicates.append(and_(*clauses))
    return or_(False, *predicates)


def coverage(data: dict, scored: int, failed: int, n: int, missing: int, reason: str | None) -> None:
    """Accumulate per-check denominators without copying targets once per metric.

    Causes describe only executions without an assessment. Do not infer a
    pass, a skip reason, or a defect from a missing check on an assessed task.
    """
    if missing:
        key = reason or "other"
        data["loss"][key] = data["loss"].get(key, 0) + missing
    if n:
        for check, bit in METRIC_BITS.items():
            if scored & bit:
                counts = data["checks"].setdefault(check, [0, 0])
                counts[0] += n
                if failed & bit:
                    counts[1] += n


def loss(reason: str | None, quality: str) -> str | None:
    """Keep raw reasons out of the hourly and customer projections."""
    if reason:
        return loss_group(reason)
    return "pending" if quality == "waiting" else None


async def summarize(db, where, *, stats_only=False):
    """One indexed scan for an hour or set of hours, independent of enabled metrics.

    Grouping sets avoid multiplying cardinalities of releases, environments and
    scorer versions. Each dimension retains up to the 64 most recent entries.
    """
    hour = func.date_trunc("hour", T.source_at, "UTC")
    masks = [T.quality, T.eligible_mask, T.failed_mask, T.reason]
    labels = [T.release, T.environment, T.policy_version]
    columns = [*masks, *labels]
    stats = [
        func.count().label("n"),
        func.count(T.current_id).label("assessed"),
        func.max(T.last_scan).label("latest"),
        func.min(T.due_at).label("oldest"),
        func.count().filter(T.due_at.is_not(None)).label("pending"),
    ]
    if stats_only:
        stmt = select(hour.label("bucket"), *masks, *stats).where(*where).group_by(hour, *masks)
    else:
        last = func.max(T.source_at)
        rank = func.row_number().over(
            partition_by=[hour, func.grouping(*columns)],
            order_by=[last.desc(), T.release, T.environment, T.policy_version, T.reason],
        )
        grouped = (
            select(hour.label("bucket"), *columns, *stats, last.label("seen"), rank.label("rank"))
            .where(*where)
            .group_by(hour, func.grouping_sets(tuple_(*masks), *labels))
            .subquery()
        )
        # Keep all outcome/mask combinations. Only optional filter menus
        # can be truncated when a project has a large number of versions.
        stmt = select(grouped).where(or_(grouped.c.quality.is_not(None), grouped.c.rank <= 64))
    rows = (await db.execute(stmt)).all()
    result = defaultdict(empty)
    for r in rows:
        data = result[r.bucket]
        if r.quality is not None:
            coverage(data, r.eligible_mask, r.failed_mask, r.assessed, r.n - r.assessed, loss(r.reason, r.quality))
            data["stats"].append(
                [
                    r.quality,
                    r.n,
                    r.assessed,
                    r.latest.isoformat() if r.latest else None,
                    r.oldest.isoformat() if r.oldest else None,
                    r.pending,
                ]
            )
        elif not stats_only:
            if r.release is not None:
                data["releases"][r.release] = r.seen.isoformat()
            elif r.environment is not None:
                data["environments"][r.environment] = r.seen.isoformat()
            elif r.policy_version is not None:
                data["policies"][str(r.policy_version)] = r.n
    if result:
        # Group scorer identities separately so individual templates and
        # provider revisions never multiply the main overview dimensions.
        last = func.max(T.source_at)
        dimensions = [A.spec, A.provider_revision, A.adapter, T.policy_version]
        ordinal = func.row_number().over(partition_by=hour, order_by=[last.desc(), *dimensions])
        versions = (
            select(
                hour.label("bucket"), *dimensions, func.count().label("n"), last.label("seen"), ordinal.label("ord")
            )
            .select_from(T)
            .join(A, and_(A.id == T.current_id, A.target_id == T.id, A.project_id == T.project_id))
            .where(*where)
            .group_by(hour, *dimensions)
            .subquery()
        )
        for row in await db.execute(select(versions).where(versions.c.ord <= 65)):
            result[row.bucket]["versions"].append(
                [row.spec, row.provider_revision, row.adapter, row.policy_version, row.n, row.seen.isoformat()]
            )
    return result


async def _scorers(reader, data):
    """Collapse hourly identity lists and hydrate one bounded version dictionary."""
    totals = defaultdict(int)
    last = {}
    days = defaultdict(set)
    overflow = False
    for at, values in data.items():
        stamps = values.get("versions", [])
        overflow |= len(stamps) > 64
        day = at.astimezone(UTC).date().isoformat()
        for spec, provider, adapter, policy, n, seen in stamps:
            key = (spec, provider, adapter, policy)
            totals[key] += n
            last[key] = max(last.get(key, ""), seen)
            days[day].add(key)
    if not totals:
        return [], {}, False
    keys = sorted(totals, key=lambda k: (last[k], k[0], k[1] or "", k[2], k[3]), reverse=True)[:64]
    overflow |= len(totals) > 64
    specs = dict(
        (
            await reader.db.execute(
                select(Spec.revision, Spec.spec).where(
                    Spec.project_id == reader.project, Spec.revision.in_({key[0] for key in keys})
                )
            )
        ).all()
    )
    return (
        [
            dict(
                spec=key[0],
                provider_revision=key[1],
                adapter=key[2],
                policy_version=key[3],
                model=specs.get(key[0], {}).get("model"),
                epoch=specs.get(key[0], {}).get("epoch"),
                extractor=specs.get(key[0], {}).get("extractor"),
                assessed=totals[key],
                metrics=[recipe["metric_name"] for recipe in specs.get(key[0], {}).get("recipes", [])],
            )
            for key in keys
        ],
        {day: [i for i, key in enumerate(keys) if key in group] for day, group in days.items()},
        overflow,
    )


async def read(reader):
    """Return current counts plus filter options across the selected time window."""
    v = reader.view
    base = [T.project_id == reader.project, T.kind == v.kind]
    where = [Rollup.project_id == reader.project, Rollup.kind == v.kind, Rollup.dirty.is_(False)]
    if v.start:
        where.append(Rollup.bucket >= v.start)
    if v.end:
        where.append(Rollup.bucket <= v.end - HOUR)
    entries = await reader.db.execute(
        select(Rollup.bucket, Rollup.counts.delete_path(["cells"]).delete_path(["members"]).delete_path(["cohorts"]))
        .where(*where)
        .order_by(Rollup.bucket)
    )
    data = {when: values for when, values in entries if values.get("v") == FORMAT}
    missing = uncovered(v.start, v.end, data)
    if missing:
        data.update(await summarize(reader.db, [*base, ranges(missing)]))
    releases = {}
    environments = {}
    for values in data.values():
        for field, registry in (("releases", releases), ("environments", environments)):
            for key, seen in values[field].items():
                registry[key] = max(registry.get(key, ""), seen)

    def recent(registry):
        return sorted(registry, key=lambda k: (registry[k], k), reverse=True)[:64]

    if v.narrowed:
        from app.infrastructure.db.repositories import miner_facets_repo

        data = await miner_facets_repo.filtered(reader)
        if data is None:
            data = await summarize(reader.db, reader.filters(), stats_only=True)
    rows = []
    checks = {}
    causes = defaultdict(int)
    for at, values in sorted(data.items()):
        for metric, (assessed, flagged) in values["checks"].items():
            check = checks.setdefault(metric, {"assessed": 0, "flagged": 0})
            check["assessed"] += assessed
            check["flagged"] += flagged
        for reason, count in values["loss"].items():
            causes[reason] += count
        for quality, n, assessed, last, due, queued in values["stats"]:
            rows.append(
                (
                    at.astimezone(UTC),
                    quality,
                    n,
                    assessed,
                    datetime.fromisoformat(last) if last else None,
                    datetime.fromisoformat(due) if due else None,
                    queued,
                )
            )
    return rows, recent(releases), recent(environments), await _scorers(reader, data), checks, dict(causes)

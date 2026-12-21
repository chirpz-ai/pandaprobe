"""Comparable controls and release histories for the current issue and source cohort."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, literal, or_, select, union_all

from app.core.miner.comparison import Comparison, compare, shared_age
from app.core.miner.grouping import interval
from app.infrastructure.db.models import (
    MinerAssessmentModel as A,
    MinerTargetModel as T,
)
from app.infrastructure.db.repositories import miner_facets_repo
from app.infrastructure.db.repositories.miner_rollups_repo import HOUR
from app.infrastructure.db.repositories.miner_views_repo import MinerViews, active_membership


class ReleaseHistory:
    """Apply the same evidence and policy constraints to members and to eligible traffic."""

    def __init__(self, reader: MinerViews, issue: UUID, match: T, basis: A, bit: int):
        self.reader = reader
        self.issue = issue
        self.match = match
        self.basis = basis
        self.bit = bit
        self.scope = [
            *reader.filters(population=True),
            T.workflow == match.workflow,
            T.environment == match.environment,
            T.eligible_mask.bitwise_and(bit) != 0,
            T.policy_version == match.policy_version,
        ]
        scorer = [
            T.current_id == A.id,
            T.project_id == A.project_id,
            T.id == A.target_id,
            A.spec == basis.spec,
            A.provider_revision.is_not_distinct_from(basis.provider_revision),
            A.adapter == basis.adapter,
        ]
        self.same = [*self.scope, *scorer]
        # Keep a narrow indexed seek around the example. Otherwise a hash
        # join of every assessment can dominate even a LIMIT 3 query.
        self.nearby = [*self.scope, select(A.id).correlate(T).where(*scorer).offset(0).exists()]

    async def controls(self) -> list[int]:
        """Seek outward on the source-time index instead of sorting all historical successes."""
        match = self.match

        async def nearest(same_release: bool):
            stmt = select(T.id, T.source_at).where(*self.nearby, T.quality == "passed")
            if same_release:
                stmt = stmt.where(T.release.is_not_distinct_from(match.release))
            sides = union_all(
                stmt.where(T.source_at >= match.source_at).order_by(T.source_at, T.id).limit(3),
                stmt.where(T.source_at < match.source_at).order_by(T.source_at.desc(), T.id.desc()).limit(3),
            )
            rows = await self.reader.db.execute(sides)
            return [r.id for r in sorted(rows, key=lambda r: (abs(r.source_at - match.source_at), r.id))]

        peers = await nearest(True)
        if len(peers) < 3:
            peers.extend(await nearest(False))
        return list(dict.fromkeys(peers))[:3]

    def _compatible(self, cell: miner_facets_repo.Cell):
        return (
            cell.workflow == self.match.workflow
            and cell.environment == self.match.environment
            and cell.eligible_mask & self.bit
            and cell.policy_version == self.match.policy_version
            and cell.spec == self.basis.spec
            and cell.provider_revision == self.basis.provider_revision
            and cell.adapter == self.basis.adapter
            and cell.issue in (None, str(self.issue))
            and cell.matches(self.reader.view, population=True)
        )

    def _raw(self, *, segmented=False):
        dims = [T.release]
        if segmented:
            dims.append(T.local_evidence["stratum"].astext)
        return (
            select(*dims, func.count(), func.count().filter(active_membership(self.issue)), func.max(T.source_at))
            .where(*self.same)
            .group_by(*dims)
        )

    async def timeline(self) -> tuple[list[dict], Comparison]:
        """Use projected totals for whole hours and raw data for any unrepresented period."""
        cells = await miner_facets_repo.read(self.reader)
        if cells is None:
            rows = await self.reader.db.execute(
                self._raw().order_by(func.max(T.source_at).desc(), T.release).limit(24)
            )
        else:
            cells = {at: [c for c in group if self._compatible(c)] for at, group in cells.items()}
            counts = defaultdict(lambda: [0, 0])
            latest = {}
            for group in cells.values():
                for cell in group:
                    counts[cell.release][int(cell.issue is not None)] += cell.n
                    latest[cell.release] = max(latest.get(cell.release, ""), cell.last)
            names = sorted(latest, key=lambda name: (name is None, name or ""))
            names.sort(key=latest.get, reverse=True)
            rows = [(name, *counts[name], datetime.fromisoformat(latest[name])) for name in names[:24]]
        history = [
            dict(release=name, eligible=n, affected=m, rate=m / n, interval=interval(m, n), last_seen=last)
            for name, n, m, last in rows
            if n
        ]
        return history, await self._compare(history, cells)

    async def _compare(self, history, cells):
        tagged = [r["release"] for r in history if r["release"]]
        if len(tagged) < 2:
            return Comparison(status="missing_baseline")
        t = self.match
        # Seek both boundaries per release. The index also works for projects
        # whose first deployment predates the selected dashboard range.
        start = select(T.source_at).where(
            T.project_id == self.reader.project,
            T.kind == t.kind,
            T.workflow == t.workflow,
            T.environment == t.environment,
        )

        def bounds(name):
            scoped = start.where(T.release == name)
            return select(
                literal(name).label("tag"),
                scoped.order_by(T.source_at, T.id).limit(1).scalar_subquery().label("first"),
                scoped.order_by(T.source_at.desc(), T.id.desc()).limit(1).scalar_subquery().label("last"),
            )

        times = await self.reader.db.execute(union_all(*(bounds(name) for name in tagged)))
        releases = [(r.tag, r.first, r.last) for r in times if r.first and r.last]
        releases.sort(key=lambda r: r[0])
        releases.sort(key=lambda r: r[1], reverse=True)
        releases = releases[:2]
        if len(releases) < 2:
            return Comparison(status="missing_baseline")
        current, baseline = (r[0] for r in releases)
        view = self.reader.view
        window = shared_age([(r[1], r[2]) for r in releases], view.start, view.end)
        if not window or releases[0][1] == releases[1][1]:
            return Comparison(
                status="insufficient_window", recurrence="awaiting_verification", current=current, baseline=baseline
            )
        # Half-open windows have at most two boundary hours per release.
        # Recompute each boundary only once regardless of its number of cells.
        totals = defaultdict(lambda: [0, 0])
        partial = []
        for name, first, _ in releases:
            lo, hi = window.bounds(first)
            if cells is None:
                partial.append(and_(T.release == name, T.source_at >= lo, T.source_at < hi))
                continue
            for at, group in cells.items():
                if at + HOUR <= lo or at >= hi or not group:
                    continue
                if at < lo or at + HOUR > hi:
                    partial.append(
                        and_(T.release == name, T.source_at >= max(lo, at), T.source_at < min(hi, at + HOUR))
                    )
                    continue
                for cell in group:
                    if cell.release == name:
                        totals[(name, cell.stratum)][int(cell.issue is not None)] += cell.n
        if partial:
            for name, code, n, m, _ in await self.reader.db.execute(
                self._raw(segmented=True).where(or_(*partial)).limit(257)
            ):
                totals[(name, code)][0] += n
                totals[(name, code)][1] += m
        pairs = []
        for (name, code), (n, m) in totals.items():
            language, _, segment = (code or "").partition(".")
            pairs.append((name, language, segment, n, m))
        return compare(current, baseline, window, pairs)

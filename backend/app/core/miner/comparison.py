"""Release comparisons on equal observed age with explicit common-support checks."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.core.evals.decisions.schema import Contract, Probability

# A group needs observations on both sides. Rates on small unmatched
# populations still have visible raw counts and Wilson intervals.
_MIN_STRATUM = 5
_MIN_ELIGIBLE = 10
_MIN_COVERAGE = 0.8
_MIX_ALERT = 0.1


@dataclass(frozen=True, slots=True)
class AgeWindow:
    """Equal elapsed time since the first observed traffic for each release."""

    start: timedelta
    stop: timedelta

    def bounds(self, first: datetime) -> tuple[datetime, datetime]:
        """Convert common release age to a half-open source-time interval."""
        return first + self.start, first + self.stop


class Comparison(Contract):
    """Use current eligible traffic to weight prior rates, with no raw segment values."""

    status: Literal[
        "comparable", "missing_baseline", "insufficient_window", "insufficient_support", "too_many_segments"
    ]
    current: str | None = None
    baseline: str | None = None
    age_start_seconds: int | None = None
    duration_seconds: int | None = None
    current_matched: int = 0
    baseline_matched: int = 0
    current_total: int = 0
    baseline_total: int = 0
    recurrence: Literal["unknown", "awaiting_verification", "observed", "none_observed", "new_signal"] = "unknown"
    current_rate: Probability | None = None
    standardized_baseline_rate: Probability | None = None
    excess_flags: float | None = None
    mix_shift: bool | None = None
    mix_distance: Probability | None = None
    dimensions: tuple[Literal["language", "segment"], ...] = ()


def shared_age(
    releases: list[tuple[datetime, datetime]],
    start: datetime | None,
    end: datetime | None,
) -> AgeWindow | None:
    """Use only overlapping, fully observed minutes of deployment age."""
    if len(releases) != 2:
        return None
    lower = max([timedelta(0), *[start - first for first, _ in releases if start]])
    upper = min(min(last, end or last) - first for first, last in releases)
    # Snap to complete elapsed minutes. An incomplete minute is not evidence
    # that a new release has stopped failing.
    minute = timedelta(minutes=1)
    stop = (upper // minute) * minute
    return AgeWindow(lower, stop) if stop - lower >= minute else None


def compare(
    current: str,
    baseline: str,
    window: AgeWindow,
    rows: list[tuple[str, str, str, int, int]],
) -> Comparison:
    """Direct standardization using common workflow, environment and scoring policy.

    Rows contain only one release, a bounded language/segment stratum and
    eligible/affected counts. They never contain trace or user identifiers.
    """
    context = dict(
        current=current,
        baseline=baseline,
        age_start_seconds=int(window.start.total_seconds()),
        duration_seconds=int((window.stop - window.start).total_seconds()),
    )
    if len(rows) > 256:
        return Comparison(status="too_many_segments", recurrence="awaiting_verification", **context)
    groups = defaultdict(dict)
    for release, language, segment, n, affected in rows:
        if release not in (current, baseline) or not 0 <= affected <= n:
            raise ValueError("Invalid comparison cohort.")
        groups[release][(language, segment)] = (n, affected)
    now, prior = groups[current], groups[baseline]
    n = sum(x for x, _ in now.values())
    b = sum(x for x, _ in prior.values())
    keys = now.keys() | prior.keys()
    dims = tuple(label for i, label in enumerate(("language", "segment")) if any(key[i] for key in keys))
    matched = [k for k in keys if min(now.get(k, (0,))[0], prior.get(k, (0,))[0]) >= _MIN_STRATUM]
    common_now = sum(now[k][0] for k in matched)
    common_before = sum(prior[k][0] for k in matched)
    context.update(
        current_total=n, baseline_total=b, current_matched=common_now, baseline_matched=common_before, dimensions=dims
    )
    if n and b and dims:
        distance = min(1.0, sum(abs(now.get(k, (0,))[0] / n - prior.get(k, (0,))[0] / b) for k in keys) / 2)
        context.update(mix_shift=distance >= _MIX_ALERT, mix_distance=distance)
    if min(common_now, common_before) < _MIN_ELIGIBLE or min(common_now / n, common_before / b) < _MIN_COVERAGE:
        return Comparison(status="insufficient_support", recurrence="awaiting_verification", **context)
    observed = sum(now[k][1] for k in matched)
    expected = sum(now[k][0] * prior[k][1] / prior[k][0] for k in matched)
    # A later release alone is never proof of resolution. Even an empty
    # matched interval only describes observed behavior within that interval.
    recurrence = (
        ("observed" if expected else "new_signal") if observed else ("none_observed" if expected else "unknown")
    )
    return Comparison(
        status="comparable",
        recurrence=recurrence,
        current_rate=observed / common_now,
        standardized_baseline_rate=min(1, expected / common_now),
        excess_flags=max(0.0, observed - expected),
        **context,
    )

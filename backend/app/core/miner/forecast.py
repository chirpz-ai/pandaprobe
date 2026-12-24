"""Estimate new traffic from complete UTC days, independent from actual accounting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import ceil
from uuid import UUID

from pydantic import Field

from app.core.evals.decisions.schema import Contract
from app.core.evals.metrics.system_one.metric import canonical
from app.core.miner.entities import Estimate, HistoryRequest
from app.core.miner.policy import POLICY_VERSION, PRICE_VERSION, Policy
from app.registry.constants import SubscriptionPlan

DAY = timedelta(days=1)


def estimate_id(
    project: UUID,
    policy: Policy,
    plan: SubscriptionPlan,
    pricing: dict,
    period_end: datetime,
    history: Estimate | HistoryRequest | None = None,
) -> str:
    """Bind reviewed scope and terms. This comparison value is not an access token.

    Freeze the proposed cap, settlement terms and any optional new analysis,
    not the changing volume estimate or the remaining account balance.
    """
    terms = [
        POLICY_VERSION,
        PRICE_VERSION,
        str(project),
        policy.model_dump(mode="json"),
        plan.value,
        pricing,
        period_end.astimezone(UTC).isoformat(),
    ]
    if history and history.origin != "live":
        terms.extend(
            [
                history.origin,
                history.kind,
                history.start.astimezone(UTC).isoformat(),
                history.end.astimezone(UTC).isoformat(),
                history.event_limit,
                history.fresh,
            ]
        )
    return sha256(canonical(terms).encode()).hexdigest()


class Day(Contract):
    """Metadata-only counts. At most one initial scan per observed session."""

    tasks: int = Field(ge=0, default=0)
    traces: int = Field(ge=0, default=0)
    sessions: int = Field(ge=0, default=0)
    reopens: int = Field(ge=0, default=0)


class Traffic(Contract):
    """The last seven complete days in order, or a bounded historical window."""

    days: tuple[Day, ...] = Field(min_length=1, max_length=367)


def _project(values: list[int], now: datetime, end: datetime) -> int:
    """Blend each observed weekday with the weekly mean, prorating partial days."""
    if len(values) != 7:
        raise ValueError("Live forecast requires seven complete UTC days")
    mean = sum(values) / 7
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    # Complete weeks use the observed weekly total. At most eight partial
    # calendar days remain even for an annual contract.
    full_weeks = max(0, (end - now) // (7 * DAY))
    cursor = now + full_weeks * 7 * DAY
    result = full_weeks * sum(values)
    day = start + full_weeks * 7 * DAY
    i = 0
    while cursor < end:
        stop = min(end, day + DAY)
        result += (mean + values[i % 7]) * 0.5 * ((stop - cursor) / DAY)
        cursor = stop
        day += DAY
        i += 1
    return ceil(result)


def forecast(
    request: Estimate,
    traffic: Traffic,
    *,
    now: datetime,
    start: datetime,
    end: datetime,
    organization_events: int,
    committed: int,
    reserved: int,
) -> dict:
    """Compare prospective demand to the pooled baseline and the remaining project cap.

    The scenario bounds replay the quietest and busiest observed day. They
    are sensitivity checks, not a statistical confidence interval.
    """
    policy = request.policy
    history = request.origin != "live"
    sample = sum(d.tasks for d in traffic.days)
    traces = [d.traces for d in traffic.days]
    sessions = [d.sessions + d.reopens for d in traffic.days]
    days = max(1, (end - start) / DAY)
    remaining = max(0, (end - now) / DAY)
    examples = not history and sample == 0
    full = ceil((sum(traces) + sum(sessions)) * days / 7)
    spread = None
    if history:
        trace_scans = sum(traces) if request.kind == "trace" else 0
        session_scans = sum(sessions) if request.kind == "session" else 0
        full = trace_scans + session_scans
    elif examples:
        example_traces = request.example_traces if policy.trace_enabled else 0
        example_sessions = request.example_sessions if policy.session_enabled else 0
        full = example_traces + example_sessions
        trace_scans = ceil(example_traces * remaining / days)
        session_scans = ceil(example_sessions * remaining / days)
    else:
        trace_scans = _project(traces, now, end)
        session_scans = _project(sessions, now, end)
        counts = [a + b for a, b in zip(traces, sessions, strict=True)]
        spread = [ceil(min(counts) * remaining), ceil(max(counts) * remaining)]

    # Count committed events once. A new history operation is incremental
    # even to the project's existing live activity.
    other = organization_events if history else max(0, organization_events - committed)
    baseline = organization_events + reserved + ceil(other * remaining / max(1, days - remaining))
    proposal = trace_scans + session_scans
    if history and request.event_limit:
        proposal = min(proposal, request.event_limit)
    if policy.cap is not None:
        room = max(0, policy.cap - committed - reserved)
        proposal = min(proposal, room)
        if spread:
            spread = [min(n, room) for n in spread]
    if spread:
        spread = [min(spread[0], proposal), max(spread[1], proposal)]
    return dict(
        sample=sample,
        example=examples,
        trace_scans=trace_scans,
        session_scans=session_scans,
        full_period_events=full,
        recommended_cap=max(100, ceil(full / 100) * 100),
        organization_events=organization_events,
        baseline=baseline,
        additional_events=proposal,
        daily_volume_scenarios=spread,
        observed_days=sum(1 for d in traffic.days if d.tasks),
        sample_eligible_traces=sum(traces) if not examples else None,
        sample_eligible_sessions=sum(d.sessions for d in traffic.days) if not examples else None,
        sample_reopens=sum(d.reopens for d in traffic.days) if not examples else None,
    )

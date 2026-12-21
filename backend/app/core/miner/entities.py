"""Stable scan identities, eligibility and policy-independent issue observation contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, model_validator

from app.core.evals.decisions.schema import Contract, MetricVerdict
from app.core.miner.evidence import Evidence, digest
from app.core.miner.policy import Approval, EstimateId, Policy, Quality


@dataclass(frozen=True, slots=True)
class Claim:
    """Fenced claim passed between worker transactions. No trace content."""

    project_id: UUID
    org_id: UUID
    target_id: int
    generation: int
    lease: UUID
    kind: str
    policy: Policy
    version: int
    origin: str


@dataclass(frozen=True, slots=True)
class PriorScan:
    """The original settlement time and corrections for one particular turn set."""

    settled_at: datetime
    corrections: int

    def correct(self, scan_id: str, now: datetime, maximum: int, window: int) -> Scan:
        """Revisiting an earlier snapshot does not reset its free correction window."""
        closed = self.corrections >= maximum or now - self.settled_at > timedelta(seconds=window)
        return Scan(scan_id, True, False, "correction window closed" if closed else None, self)


@dataclass(frozen=True, slots=True)
class Scan:
    """The logical billing identity is separate from the digest of the inference."""

    id: str
    correction: bool
    reopened: bool
    reason: str | None = None
    prior: PriorScan | None = None


def identify(
    *,
    project: UUID,
    secret: str,
    kind: str,
    source: str,
    intent: str,
    turns: list[str],
    previous_turns: list[UUID] | None,
    last_scan_id: str | None,
    last_scan: datetime | None,
    now: datetime,
    reopens: int,
    corrections: int,
    max_reopens: int,
    max_corrections: int,
    window: int,
) -> Scan:
    """Authorize new turns and bound free remediation. Ambiguous membership is never charged."""
    prior = {str(t) for t in previous_turns or ()}
    current = set(turns)
    logical = digest(secret, project, kind, source, sorted(current), intent)
    if not last_scan_id or not last_scan:
        return Scan(logical, False, False)
    if kind == "session" and current != prior:
        if not prior or not prior < current:
            return Scan(logical, False, False, "ambiguous change in conversation")
        if reopens >= max_reopens:
            return Scan(logical, False, False, "session reopen limit")
        return Scan(logical, False, True)
    return PriorScan(last_scan, corrections).correct(last_scan_id, now, max_corrections, window)


def assess_quality(verdicts: dict[str, MetricVerdict], evidence: Evidence) -> Quality:
    """An incident outranks missing coverage. Mere absence of flags cannot establish a pass."""
    if any(v.passed is False for v in verdicts.values()):
        return Quality.FLAGGED
    if not verdicts or not any(v.score is not None for v in verdicts.values()):
        return Quality.UNAVAILABLE
    incomplete = any(
        reason
        in {
            "incomplete evidence",
            "input budget exceeded",
            "retrieval coverage incomplete",
            "reply redacted",
            "execution steps withheld",
            "missing input",
            "missing actual_output",
            "unclear task boundary",
            "missing arguments",
            "tool sharing disabled",
        }
        for reason in evidence.projection.skipped.values()
    )
    if (
        incomplete
        or evidence.omissions
        or any(v.passed is None and not v.diagnostic_only for v in verdicts.values())
        or any(d.get("success_claim") or d["category"] == "terminal_error" for d in evidence.diagnostics)
    ):
        return Quality.UNCERTAIN
    return Quality.PASSED


def overage_increment(base: int, additional: int, allowance: int | None, rate: Decimal) -> Decimal:
    """Estimate the marginal impact of the proposal on the existing shared plan."""
    if allowance is None:
        return Decimal(0)
    return rate * (max(0, base + additional - allowance) - max(0, base - allowance))


class Estimate(Contract):
    """Local-only forecast. Optional volumes are an explicit example for new projects."""

    policy: Policy
    origin: Literal["live", "backfill", "catch_up"] = "live"
    kind: Literal["trace", "session"] | None = None
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    event_limit: int | None = Field(default=None, gt=0, le=10000000)
    fresh: StrictBool = False
    example_traces: int = Field(ge=0, le=1000000000, default=10000)
    example_sessions: int = Field(ge=0, le=1000000000, default=1000)

    @model_validator(mode="after")
    def history_bounds(self):
        """Use explicit UTC half-open windows for all history operations."""
        if self.origin != "live" and (
            not self.start
            or not self.end
            or self.end <= self.start
            or not self.kind
            or not self.policy.names(self.kind)
            or self.end - self.start > timedelta(days=366)
        ):
            raise ValueError("History requires a supported scope and an ordered window of at most 366 days.")
        return self


class HistoryRequest(Contract):
    """A priced, bounded intent separate from prospective activation."""

    expected_version: int = Field(ge=1)
    origin: Literal["backfill", "catch_up"]
    kind: Literal["trace", "session"]
    start: AwareDatetime
    end: AwareDatetime
    event_limit: int = Field(gt=0, le=10000000)
    fresh: StrictBool = False
    accepted: Approval
    estimate_id: EstimateId


class WorkRepository(Protocol):
    """Contract used by admission, recovery and the isolated worker loop."""

    async def claim(self, limit: int) -> list[Claim]:
        """Lease a bounded, fair batch and commit before external work."""
        ...

    async def recover(self, limit: int) -> int:
        """Fence dead workers and release outstanding authorizations."""
        ...

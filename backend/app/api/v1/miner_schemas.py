"""Typed management-plane responses for Miner, with no raw source payload fields."""

from __future__ import annotations

from datetime import date as Day
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.core.evals.decisions.schema import Contract, MetricVerdict, Probability
from app.core.miner.comparison import Comparison
from app.core.miner.grouping import Signature
from app.core.miner.investigation import Reference, ToolExpectation
from app.core.miner.policy import Policy, Quality, State
from app.core.miner.views import AuditLane
from app.infrastructure.redis.miner_health import DispatchState
from app.registry.constants import SubscriptionPlan
from app.registry.settings import MinerThroughput

Kind = Literal["trace", "session"]
Origin = Literal["live", "backfill", "catch_up"]
QuestionKind = Literal["noul", "score", "choice"]


class Lifecycle(Contract):
    """Effective admission state, including transient capacity deferrals."""

    state: State
    version: int
    policy_version: int
    policy: Policy | None
    activated_at: AwareDatetime | None
    since: AwareDatetime | None
    gap_start: AwareDatetime | None
    reason: str | None
    retry_at: AwareDatetime | None
    pending: int
    deferred: int = 0
    oldest_deferred_at: AwareDatetime | None = None
    # Older clients and stored command receipts include this deployment flag.
    enabled: bool = Field(default=True, deprecated=True, description="Use state for the project lifecycle.")
    recomputing: bool
    requires_approval: bool = False


class ConsentVersions(Contract):
    """Current versions that must be explicitly accepted before activation."""

    policy_version: str
    price_version: str


class MinerStatus(Lifecycle):
    """Read permissions and policy versions for the current principal."""

    can_manage: bool
    dispatch: DispatchState
    organization_throughput: MinerThroughput
    required_consent: ConsentVersions


class QuestionSummary(Contract):
    """Question wording, kind and relative importance within a recipe."""

    type: QuestionKind
    summary: str
    weight: float


class MetricDefinition(Contract):
    """Supported metric, requirements and default classification."""

    metric_name: str
    automatic: bool
    guidance: str
    scope: Kind
    template_revision: str
    requires: tuple[str, ...]
    questions: list[QuestionSummary]
    threshold: Probability
    direction: Literal["higher", "lower"]
    eval_mode: Literal["system_one"]
    unavailable_if: list[str]


class Catalog(Contract):
    """Metric templates available for this version of Miner."""

    items: list[MetricDefinition]


class Forecast(Contract):
    """Local eligibility and pooled allowance simulation. Money is decimal USD text."""

    estimate_id: str
    sample: int
    sample_start: AwareDatetime
    sample_end: AwareDatetime
    example: bool
    trace_scans: int
    session_scans: int
    additional_events: int
    full_period_events: int
    recommended_cap: int
    period_end: AwareDatetime
    allowance: int | None
    organization_events: int
    baseline: int
    unit_price: str
    plan: SubscriptionPlan
    incremental_overage: str
    overage_without: str
    overage_with: str
    assumptions: str
    sample_eligible_traces: int | None
    sample_eligible_sessions: int | None
    observed_days: int = 0
    sample_reopens: int | None = None
    daily_volume_scenarios: tuple[int, int] | None = None


class DailyUsage(Contract):
    """One UTC publication date, optionally filtered to one origin."""

    date: Day
    trace: int
    session: int


class Usage(Contract):
    """The two settlement categories form a subtotal within the shared event pool."""

    decision_trace_evals: int
    decision_session_evals: int
    total_events: int
    reserved: int
    cap: int | None
    uncapped: bool
    remaining: int | None
    warning: Literal[80, 95, 100] | None
    today: int
    share: float
    origins: dict[Origin, int]
    daily: list[DailyUsage]
    period_start: AwareDatetime
    period_end: AwareDatetime
    forecast: Forecast
    skipped: int
    deferred: int
    failed: int
    retried: int
    corrected: int

    @model_validator(mode="after")
    def reconcile(self):
        """Never present the same settlement twice, including under origin filters."""
        if (
            self.total_events != self.decision_trace_evals + self.decision_session_evals
            or sum(self.origins.values()) != self.total_events
        ):
            raise ValueError("Inconsistent Miner subtotal.")
        return self


class Scorer(Contract):
    """One compatible model, bundle and classification policy in the view."""

    policy_version: int
    spec: str
    provider_revision: str | None
    adapter: str
    model: str | None
    epoch: str | None
    extractor: str | None
    metrics: list[str]
    assessed: int


class Coverage(Contract):
    """Daily assessed coverage on the source time axis."""

    date: Day
    total: int
    versions: list[int]
    flagged: int
    assessed: int


class CheckCoverage(Contract):
    """Distinct current assessments and flags for one check within the requested filters."""

    assessed: int = Field(ge=0)
    flagged: int = Field(ge=0)


class Overview(Contract):
    """Exact visible target counts and feedback for the selected cohort."""

    snapshot: str
    watermark: int
    layout: int
    policy_version: int
    counts: dict[Quality, int]
    eligible: int
    assessed: int
    coverage: Probability | None
    checks: dict[str, CheckCoverage]
    unassessed: dict[str, int]
    queued: int
    lag_seconds: int
    last_scan: AwareDatetime | None
    releases: list[str]
    environments: list[str]
    trend: list[Coverage]
    scorers: list[Scorer]
    scorers_truncated: bool
    time_basis: Literal["source_at"]

    @model_validator(mode="after")
    def reconcile(self):
        """Ensure the same cohort underlies the coverage and status breakdowns."""
        if (
            sum(self.counts.values()) != self.eligible
            or sum(self.unassessed.values()) != self.eligible - self.assessed
            or any(n < 0 for n in self.unassessed.values())
            or any(not c.flagged <= c.assessed <= self.assessed for c in self.checks.values())
        ):
            raise ValueError("Inconsistent assessment coverage.")
        return self


class Invalidation(Contract):
    """A compact instruction for a client advancing the project clock."""

    snapshot: str
    watermark: int
    invalidate: list[Literal["overview", "map", "session-links", "issues", "usage", "nodes"]]


class Area(Contract):
    """Exact creation-time counts. A live outline is recounted by each subsequent view."""

    snapshot: str
    follow_updates: bool
    handle: UUID
    total: int
    counts: dict[Quality, int]
    expires_in: int


class Page[Item](Contract):
    """Keyset page, scoped to the immutable filter and layout identity."""

    cursor: str | None
    snapshot: str
    items: list[Item]


class Node(Contract):
    """Accessible trace or conversation row, excluding source content."""

    id: int
    trace_id: UUID | None
    workflow: str
    session_id: str | None
    release: str | None
    environment: str | None
    source_at: AwareDatetime
    quality: Quality
    failed_mask: int
    eligible_mask: int
    primary_issue: UUID | None
    reason: str | None


class AuditSample(Contract):
    """One selection from a filtered population, without copying text or issuing a scan."""

    snapshot: str
    sample_id: str
    lane: AuditLane
    seed: int
    population: int
    inclusion_probability: Probability | None
    items: list[Node]


class QuestionResult(Contract):
    """Stored probability positions, rubric, credit and provider confidence."""

    type: QuestionKind
    instructions: str
    weight: float
    levels: tuple[str, ...] | None = None
    options: dict[str, Probability | None] | None = None
    order: tuple[str, ...] | None = None
    probabilities: tuple[Probability, ...]
    confidence: Probability
    reported_score: float | None
    credit: Probability | None


class MetricResult(MetricVerdict):
    """Recoverable per-question evidence. A diagnostic never sets a metric verdict."""

    metric_name: str
    eval_mode: Literal["system_one"]
    template_revision: str
    direction: Literal["higher", "lower"]
    default_threshold: Probability
    calibration_revision: str | None
    questions: list[QuestionResult]


class Membership(Contract):
    """One active failure observation. A single node can have many memberships."""

    id: UUID
    label: str
    status: str
    metric: str
    handles: list[str]
    severity: int
    distance: float | None


class NodeDetail(Contract):
    """Assessment and provenance, or a precise reason that evidence is unavailable."""

    target_id: int
    trace_id: UUID | None
    kind: Kind
    workflow: str
    environment: str | None
    release: str | None
    session_id: str | None
    generation: int
    quality: Quality
    reason: str | None
    source_at: AwareDatetime
    metrics: list[MetricResult]
    evidence: list[Reference]
    issues: list[Membership]
    skipped: dict[str, str]
    diagnostics: list[dict]
    session_members: list[UUID]
    deployment: dict[str, str]
    expected: ToolExpectation
    execution_id: str | None
    freshness: Literal["current", "stale", "unavailable"]
    local_only: bool = False
    operations: list[str] = Field(default_factory=list)
    assessed_at: AwareDatetime | None = None
    model: str | None = None
    provider_revision: str | None = None
    adapter: str | None = None
    bundle_revision: str | None = None
    policy_revision: int | None = None
    extractor: str | None = None
    tool_match: Probability | None = None
    source_policy: dict | None = None
    assessment_generation: int | None = None
    observation_id: int | None = None


class SessionLinks(Contract):
    """Ordered adjacent target IDs, ordinal, elapsed milliseconds and overlap flag."""

    edges: list[tuple[int, int, int, int, bool]]
    truncated: bool
    cursor: str | None
    snapshot: str
    visible_segments: int
    budget: int


class IssueTrend(Contract):
    """Two complete adjacent windows over compatible populations."""

    hours: int
    end: AwareDatetime
    recent_eligible: int
    recent_affected: int
    prior_eligible: int
    prior_affected: int
    excess: float | None


class Issue(Contract):
    """Stable structural group, rank, comparable denominator and map anchor."""

    id: UUID
    label: str
    family: str
    status: str
    assignee_membership_id: UUID | None
    revision: int
    severity: int
    rank: int
    affected: int
    eligible: int
    population: int
    rate: Probability | None
    interval: tuple[Probability, Probability] | None
    first_seen: AwareDatetime
    last_seen: AwareDatetime
    localized: int
    high_impact_singleton: bool
    trend: IssueTrend
    workflow: str
    environment: str | None
    anchor: tuple[int, int]
    focus_position: tuple[int, int] | None
    example: int
    group_version: int


class Release(Contract):
    """Raw, unadjusted counts within one scoring cohort."""

    release: str | None
    eligible: int
    affected: int
    rate: Probability
    interval: tuple[Probability, Probability]
    last_seen: AwareDatetime


class ReviewEntry(Contract):
    """An immutable reviewer attribution, distinct from the original observation."""

    action: str
    reason: str
    revision: int
    at: AwareDatetime
    actor_id: UUID | None
    assignee_membership_id: UUID | None


class IssueDetail(Issue):
    """A bounded reproduction set and equal-age release comparison."""

    snapshot: str
    features: Signature
    representatives: dict[Literal["central", "severe", "outlier"], int]
    controls: list[int]
    releases: list[Release]
    comparison_spec: str
    comparison_policy_version: int
    comparison_provider_revision: str | None
    comparison: Comparison
    excess_flags: float | None
    reviews: list[ReviewEntry]


class ReviewReceipt(Contract):
    """New review revision and destination of any structural edit."""

    id: UUID
    revision: int
    status: str
    assignee_membership_id: UUID | None = None
    destination: UUID | None


class HistoryJob(Contract):
    """A separate bounded authorization for historical scans."""

    id: UUID
    status: Literal["active", "queued", "complete", "cancelled"]
    fresh: bool
    origin: Literal["backfill", "catch_up"]
    kind: Kind
    limit: int
    enqueued: int
    completed: int
    start: AwareDatetime
    end: AwareDatetime


class ViewportFrame(Contract):
    """Consistent read-only snapshot for clients recovering from concurrent writes."""

    overview: Overview
    issues: Page[Issue]
    tiles: dict[str, str]
    nodes: Page[Node] | None = None
    links: SessionLinks | None = None
    path: SessionLinks | None = None
    conversation: SessionLinks | None = None
    detail: IssueDetail | None = None
    members: Page[Node] | None = None

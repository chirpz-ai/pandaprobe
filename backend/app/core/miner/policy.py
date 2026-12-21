"""Project configuration, explicit consent, scope and lifecycle policy."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, StrictBool, model_validator

from app.core.evals.decisions.schema import Contract, Probability
from app.core.evals.metrics.system_one.metric import AUTOMATIC_METRICS, RECIPES, RETRIEVAL_METRICS, TOOL_METRICS
from app.registry.constants import SubscriptionPlan, SubscriptionStatus
from app.registry.exceptions import ConflictError

POLICY_VERSION = "miner-v1"
PRICE_VERSION = "pooled-events-v1"
LAYOUT_VERSION = 1
GROUPING_VERSION = 1
Label = Annotated[str, Field(min_length=1, max_length=255)]
EstimateId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _approval(value: object) -> Literal[True]:
    if value is not True:
        raise ValueError("Explicit approval is required.")
    return True


Approval = Annotated[Literal[True], BeforeValidator(_approval)]


class State(StrEnum):
    """Operator-visible state. Draining never admits a new dispatch."""

    DISABLED = "DISABLED"
    RUNNING = "RUNNING"
    DRAINING = "DRAINING"
    PAUSED = "PAUSED"
    LIMITED = "LIMITED"
    ERROR = "ERROR"


class Quality(StrEnum):
    """Quality is separate from the queue state."""

    WAITING = "waiting"
    PASSED = "passed"
    FLAGGED = "flagged"
    UNCERTAIN = "uncertain"
    UNAVAILABLE = "unavailable"
    STALE = "stale"


class Policy(Contract):
    """A self-contained, immutable consent scope. An absent cap never implies unlimited."""

    mode: Literal["automatic", "custom"] = "automatic"
    trace_enabled: StrictBool = True
    session_enabled: StrictBool = True
    trust_session_close: StrictBool = False
    cap: int | None = Field(default=None, ge=1, le=2_000_000_000, strict=True)
    uncapped: StrictBool = False
    metrics: tuple[str, ...] = Field(default=(), max_length=len(RECIPES))
    thresholds: dict[str, Probability] = Field(default_factory=dict)
    environments: tuple[Label, ...] = Field(default=(), max_length=32)
    tags: tuple[Label, ...] = Field(default=(), max_length=32)
    excluded_tags: tuple[Label, ...] = Field(default=(), max_length=32)
    excluded_tools: tuple[Label, ...] = Field(default=(), max_length=64)
    excluded_fields: tuple[Label, ...] = Field(default=(), max_length=64)
    share_tools: StrictBool = True
    share_retrieval: StrictBool = True
    trace_quiet_seconds: int = Field(default=60, ge=1, le=300)
    session_quiet_seconds: int = Field(default=1800, ge=60, le=86400)
    requests_per_minute: int = Field(default=300, ge=1, le=1_000_000, strict=True)
    max_reopens: int = Field(default=3, ge=0, le=20)

    def with_default_rate(self, maximum: int) -> Self:
        """Apply the organization's negotiated rate only for an omitted project throttle."""
        if "requests_per_minute" in self.model_fields_set:
            return self
        return self.model_copy(update={"requests_per_minute": maximum})

    def names(self, kind: str) -> tuple[str, ...]:
        """Compute the exact ordered recipe set enabled for one target kind."""
        if not (self.trace_enabled if kind == "trace" else self.session_enabled):
            return ()
        return tuple(
            name
            for name, recipe in RECIPES.items()
            if recipe.scope == kind
            and name in (AUTOMATIC_METRICS if self.mode == "automatic" else self.metrics)
            and (self.share_retrieval or name not in RETRIEVAL_METRICS)
            and (self.share_tools or name not in TOOL_METRICS)
        )

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        """Reject invalid scope, unsupported checks and unauthorized unlimited operation."""
        if (self.cap is None) != self.uncapped:
            raise ValueError("Choose a project cap or explicitly select uncapped.")
        if self.mode == "automatic" and (
            self.metrics or self.thresholds or not self.trace_enabled or self.tags or self.environments
        ):
            raise ValueError("Use Custom for restricted metrics, environments or thresholds.")
        enabled = set(self.names("trace") + self.names("session"))
        if (
            not enabled
            or not set(self.metrics) <= enabled
            or not self.thresholds.keys() <= enabled
            or len(set(self.metrics)) != len(self.metrics)
        ):
            raise ValueError("Select supported, unique metrics in the enabled scopes.")
        if self.trace_enabled != bool(self.names("trace")) or self.session_enabled != bool(self.names("session")):
            raise ValueError("Each enabled scope needs at least one metric.")
        return self

    def matches(self, environment: str | None, tags: list[str]) -> bool:
        """Treat a privacy exclusion as stronger than any explicit inclusion."""
        return (
            (not self.environments or environment in self.environments)
            and set(self.tags) <= set(tags)
            and not (set(self.excluded_tags).union({"pandaprobe:private", "pandaprobe:internal"}) & set(tags))
        )


class Consent(Contract):
    """Require current policy and price acceptance on activation or material change."""

    policy_version: Literal["miner-v1"]
    price_version: Literal["pooled-events-v1"]
    allow_egress: Approval
    accept_overage: Approval


def consent_current(consent: dict | None, plan: SubscriptionPlan, pricing: dict) -> bool:
    """Check every stored approval, even on a resume, reuse or late publication."""
    return bool(
        consent
        and consent.get("policy_version") == POLICY_VERSION
        and consent.get("price_version") == PRICE_VERSION
        and consent.get("allow_egress") is True
        and consent.get("accept_overage") is True
        and consent.get("plan") == plan
        and consent.get("pricing") == pricing
    )


class Mutation(Contract):
    """Optimistic project fence and optional configuration revision."""

    expected_version: int = Field(ge=0)
    policy: Policy | None = None
    consent: Consent | None = None
    estimate_id: EstimateId | None = None


def transition(current: State, action: str, pending: int) -> tuple[State, State | None]:
    """Return the new state and the intended state after authorized attempts drain."""
    allowed = {
        "start": {State.DISABLED},
        "pause": {State.RUNNING, State.LIMITED, State.ERROR},
        "stop": {State.RUNNING, State.PAUSED, State.ERROR, State.LIMITED},
        "resume": {State.PAUSED, State.ERROR},
        "configure": {State.RUNNING, State.PAUSED, State.LIMITED, State.ERROR, State.DISABLED},
    }
    if current not in allowed.get(action, set()):
        raise ConflictError(f"Cannot {action} a {current} Miner.")
    if action == "configure":
        return current, None
    if action in ("start", "resume"):
        return State.RUNNING, None
    target = State.DISABLED if action == "stop" else State.PAUSED
    return (State.DRAINING, target) if pending else (target, None)


def entitled(plan: SubscriptionPlan, status: SubscriptionStatus, *, local: bool, pooled: bool = True) -> bool:
    """Use server environment and subscription status only. Match the platform's past-due grace."""
    from app.core.billing.plans import get_plan_config

    return (
        pooled
        and get_plan_config(plan).miner_allowed
        and status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE)
        and (plan != SubscriptionPlan.DEVELOPMENT or local)
    )

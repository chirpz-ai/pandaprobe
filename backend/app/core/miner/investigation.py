"""Versioned, read-only Investigation Context contract, independent from dashboard geometry."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.core.evals.decisions.schema import Contract, Probability


class Reference(Contract):
    """A localized source handle, valid only with its generation and project authorization."""

    handle: str = Field(pattern=r"^E[1-9][0-9]{0,3}$")
    trace_id: UUID
    span_id: UUID | None = None
    span_kind: str | None = None
    parent_id: UUID | None = None
    field: str
    operation: str | None = None
    at: datetime | None = None
    status: str | None = None
    turn: int | None = None
    hash: str = Field(pattern=r"^[0-9a-f]{32}$")
    availability: Literal["available", "redacted", "unavailable", "expired", "inapplicable"] = "available"


class ToolExpectation(Contract):
    """Separate an explicit prohibition from unavailable, private or malformed guidance."""

    provenance: Literal["self_reported"]
    specified: bool
    tools: list[str] = Field(max_length=32)

    @model_validator(mode="after")
    def check_names(self):
        """Reject hidden or partial expectations in the investigation contract."""
        from app.core.miner.privacy import tool_name

        if self.tools and (not self.specified or not all(tool_name(name) for name in self.tools)):
            raise ValueError("Invalid tool expectation.")
        return self


class Observation(Contract):
    """A single recorded or corrected execution with no raw prompt copy."""

    target_id: int
    trace_id: UUID | None = None
    session_id: str | None = None
    execution_id: str | None = None
    kind: Literal["trace", "session"]
    generation: int
    assessed_at: datetime
    model: str
    provider_revision: str | None = None
    bundle_revision: str
    policy_revision: int
    extractor: str
    release: str | None = None
    metrics: list[dict]
    evidence: list[Reference]
    diagnostics: list[dict]
    skipped: dict[str, str]
    deployment: dict[str, str]
    issues: list[dict]
    operations: list[str]
    adapter: str
    tool_match: Probability | None
    source_policy: dict
    observation_id: int
    assessment_generation: int
    expected: ToolExpectation
    session_members: list[UUID]
    provenance: Literal["self_reported"] = "self_reported"
    freshness: Literal["current", "stale", "unavailable"] = "current"

    @model_validator(mode="after")
    def references_belong_to_observation(self):
        """Keep every issue shortlist local and every source inside the current execution."""
        if not 1 <= self.assessment_generation <= self.generation:
            raise ValueError("Invalid source generation.")
        if self.kind == "trace":
            if not self.trace_id or self.session_members or any(ref.turn is not None for ref in self.evidence):
                raise ValueError("Invalid trace scope.")
        elif (
            self.trace_id
            or not self.session_id
            or not self.session_members
            or len(set(self.session_members)) != len(self.session_members)
        ):
            raise ValueError("Invalid session scope.")
        valid = {self.trace_id} if self.kind == "trace" else set(self.session_members)
        handles = {ref.handle for ref in self.evidence}
        if len(handles) != len(self.evidence) or any(ref.trace_id not in valid for ref in self.evidence):
            raise ValueError("Mismatched source or repeated evidence handle.")
        for item in self.issues + self.diagnostics:
            direct = [item[k] for k in ("handle", "later_success") if k in item]
            sources = item.get("handles", [])
            if not isinstance(sources, list) or any(
                not isinstance(k, str) or k not in handles for k in [*direct, *sources]
            ):
                raise ValueError("Unresolvable evidence localization.")
        if self.kind == "session" and any(
            not ref.turn
            or not 1 <= ref.turn <= len(self.session_members)
            or ref.trace_id != self.session_members[ref.turn - 1]
            for ref in self.evidence
        ):
            raise ValueError("Unresolvable turn reference.")
        return self


class InvestigationContext(Contract):
    """Version 1. Reauthorize on access, reject obsolete issue revisions, and never grant tools."""

    schema_version: Literal["1.0"] = "1.0"
    project_id: UUID
    issue_id: UUID
    issue_revision: int
    snapshot_id: str
    as_of: AwareDatetime
    expires_at: AwareDatetime
    freshness: Literal["current", "stale", "expired"]
    permissions: tuple[Literal["read_project_evidence"]] = ("read_project_evidence",)
    workflow: str
    environment: str | None
    status: str
    assignee_membership_id: UUID | None = None
    suspected_issue: str
    severity: int
    cause: Literal["unverified"] = "unverified"
    cohort: dict
    affected: int
    eligible: int
    releases: list[dict]
    representatives: dict[str, int]
    failures: list[Observation]
    controls: list[Observation]
    reviews: list[dict]
    redaction: dict
    validation: dict
    gaps: list[str]
    repository_mapping: None = None

    def current_at(self, at: datetime, *, project_id: UUID, snapshot_id: str) -> bool:
        """Check a consumer's current project, refreshed snapshot and expiration locally."""
        return (
            self.as_of <= at < self.expires_at
            and project_id == self.project_id
            and snapshot_id == self.snapshot_id
            and self.freshness == "current"
            and all(o.freshness == "current" for o in [*self.failures, *self.controls])
        )

    @model_validator(mode="after")
    def validate_context(self):
        """Prevent inconsistent population counts or dangling example pointers."""
        if self.expires_at <= self.as_of or not 0 < self.affected <= self.eligible:
            raise ValueError("Invalid snapshot bounds or population.")
        examples = {o.target_id for o in self.failures}
        controls = {o.target_id for o in self.controls}
        if not examples or not set(self.representatives.values()) <= examples:
            raise ValueError("Missing representative observations.")
        if examples & controls or len(examples) != len(self.failures) or len(controls) != len(self.controls):
            raise ValueError("Observations must be distinct across examples and controls.")
        expected = str(self.issue_id)
        for row in [*self.failures, *self.controls]:
            matches = any(str(issue.get("id")) == expected for issue in row.issues)
            if matches != (row.target_id in examples):
                raise ValueError("Unexpected issue membership.")
        return self

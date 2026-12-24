"""Reauthorize and hydrate immutable score slots into live, reference-only evidence."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Text, case, cast, func, select

from app.core.evals.decisions.schema import Bundle
from app.core.evals.decisions.scoring import score_bundle, unpack
from app.core.miner.evidence import tool_expectations
from app.core.miner.investigation import InvestigationContext, Observation, Reference
from app.core.miner.manifest import unpack_manifest
from app.core.miner.policy import Policy
from app.core.miner.privacy import SECRET, excluded_path, field_name
from app.infrastructure.db.models import (
    MinerAssessmentModel as A,
    MinerEvidenceModel as Binding,
    MinerFindingModel as F,
    MinerIssueModel as Issue,
    MinerPolicyModel as Miner,
    MinerSpecModel as Spec,
    MinerTargetModel as T,
    SpanModel as Span,
    TraceModel as Trace,
)
from app.infrastructure.db.repositories.miner_issues_repo import IssueRepository
from app.infrastructure.db.repositories.miner_repo import subscription
from app.infrastructure.db.repositories.miner_views_repo import MinerViews
from app.registry.exceptions import ConflictError, NotFoundError
from app.registry.settings import settings

DEPLOYMENT = (
    "service",
    "deployment",
    "commit_sha",
    "build_digest",
    "prompt_version",
    "tool_version",
    "schema_version",
    "retrieval_index",
    "feature_flag_version",
    "model",
    "execution_id",
    "verifier",
)


class EvidenceService:
    """Use the same assessment and source resolution for the drawer and context v1."""

    def __init__(self, reader: MinerViews):
        self.reader = reader
        self.db = reader.db
        self.project = reader.project

    async def node(self, id: int, *, filtered: bool = True) -> dict:
        """Recheck project, current pointer, source ownership and manifest generation."""
        where = self.reader.filters() if filtered else [T.project_id == self.project]
        t = await self.db.scalar(select(T).where(*where, T.id == id))
        if not t:
            raise NotFoundError()
        self.reader.observe(t)
        fields = [func.left(Trace.metadata_["miner." + name].astext, 129).label(name) for name in DEPLOYMENT]
        # Preserve the original JSON type. A string containing "[]" is
        # invalid guidance, and truncated names could reverse a verdict.
        raw = Trace.metadata_["miner.expected_tools"]
        fields.append(
            case(((func.jsonb_typeof(raw) == "array") & (func.octet_length(cast(raw, Text)) <= 4096), raw)).label(
                "expected_tools"
            )
        )
        if t.trace_id:
            source_condition = Trace.trace_id == t.trace_id
        elif t.current_id and t.turn_ids:
            source_condition = (Trace.trace_id == t.turn_ids[-1]) & (Trace.session_id == t.conversation_id)
        else:
            source_condition = Trace.session_id == t.conversation_id
        source = (
            (
                await self.db.execute(
                    select(*fields, Miner.policy)
                    .join(Miner, Miner.project_id == Trace.project_id)
                    .where(Trace.project_id == self.project, source_condition)
                    .order_by(Trace.started_at.desc(), Trace.trace_id.desc())
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        if not source:
            raise NotFoundError()
        policy = Policy.model_validate(source["policy"])
        excluded = frozenset(field_name(name) for name in policy.excluded_fields)
        deployment = {
            key: v
            for key, v in source.items()
            if key in DEPLOYMENT
            and "metadata" not in excluded
            and not excluded_path(excluded, "metadata", "miner", field_name(key))
            and v
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", v)
            and "://" not in v
            and ".." not in v
            and not SECRET.search(v)
        }
        tools = tool_expectations(source["expected_tools"], policy, excluded) if t.trace_id else None
        expected = {"provenance": "self_reported", "specified": tools is not None, "tools": tools or []}
        base = dict(
            target_id=t.id,
            trace_id=t.trace_id,
            kind=t.kind,
            workflow=t.workflow,
            environment=t.environment,
            release=t.release,
            session_id=t.session_id,
            generation=t.generation,
            quality=t.quality,
            reason=t.reason,
            source_at=t.source_at,
            metrics=[],
            evidence=[],
            issues=[],
            skipped={},
            diagnostics=[],
            session_members=(t.turn_ids or []) if t.current_id else [],
            deployment=deployment,
            expected=expected,
            execution_id=deployment.get("execution_id"),
            freshness="stale" if t.quality == "stale" else "unavailable",
        )
        if not t.current_id:
            if t.local_evidence and t.local_evidence.get("generation") == t.generation:
                base.update(t.local_evidence, local_only=True)
            return base
        row = (
            await self.db.execute(
                select(A, Spec, Binding)
                .join(Spec, (Spec.project_id == A.project_id) & (Spec.revision == A.spec))
                .join(
                    Binding,
                    (Binding.project_id == A.project_id)
                    & (Binding.target_id == A.target_id)
                    & (Binding.assessment_id == A.id),
                )
                .where(
                    A.id == t.current_id,
                    A.target_id == id,
                    A.project_id == self.project,
                    Binding.generation == t.generation,
                )
            )
        ).first()
        if not row:
            raise ConflictError("Current assessment is no longer available.")
        assessment, spec, ref = row
        bundle = Bundle.model_validate(spec.spec)
        answers = unpack(bundle, assessment.slots)
        verdicts = score_bundle(bundle, answers, ref.thresholds, tool_match=assessment.tool_match)
        metrics = []
        cohort = (self.project, t.workflow, t.environment, assessment.spec, assessment.provider_revision)
        curves = {c.metric_name: c for c in settings.MINER_CALIBRATIONS if c.cohort[:-1] == cohort}
        applied = {}
        for r in bundle.recipes:
            verdict = verdicts[r.metric_name]
            curve = curves.get(r.metric_name)
            if curve and verdict.score is not None:
                risk = curve.risk(r.metric_name, assessment.spec, verdict.score)
                verdict = verdict.model_copy(update={"risk": risk})
                applied[r.metric_name] = curve.revision
            questions = []
            for i, q in enumerate(r.questions):
                answer = answers[f"{r.metric_name}_q{i}"]
                questions.append({**q.model_dump(), **answer.model_dump(), "credit": verdict.contributions[i]})
            metrics.append(
                dict(
                    metric_name=r.metric_name,
                    eval_mode=r.eval_mode,
                    template_revision=r.template_revision,
                    direction=r.direction,
                    default_threshold=r.threshold,
                    calibration_revision=applied.get(r.metric_name),
                    questions=questions,
                    **verdict.model_dump(),
                )
            )
        issues = (
            (
                await self.db.execute(
                    select(Issue.id, Issue.label, Issue.status, F.metric, F.handles, F.severity, F.distance)
                    .join(F, (F.issue_id == Issue.id) & (F.project_id == Issue.project_id))
                    .where(
                        F.project_id == self.project,
                        F.assessment_id == t.current_id,
                        F.target_id == t.id,
                        F.active.is_(True),
                    )
                    .order_by(F.severity.desc())
                )
            )
            .mappings()
            .all()
        )
        base.update(
            metrics=metrics,
            evidence=unpack_manifest(ref.manifest),
            diagnostics=ref.diagnostics,
            skipped=ref.skipped,
            freshness="current",
            assessed_at=assessment.assessed_at,
            model=bundle.model,
            provider_revision=assessment.provider_revision,
            bundle_revision=assessment.spec,
            policy_revision=t.policy_version,
            extractor=bundle.extractor,
            issues=[dict(item) for item in issues],
            tool_match=assessment.tool_match,
            operations=ref.path,
            source_policy={
                "assessment_revision": assessment.policy_version,
                "severity": "structural-v1",
                "calibration": applied or "unavailable",
                "selection": "deterministic",
                "session_close": (t.local_evidence or {}).get("closure"),
                "provisional": (t.local_evidence or {}).get("provisional", False),
            },
            assessment_generation=assessment.generation,
            observation_id=assessment.id,
        )
        return base

    async def resolve(self, id: int, handle: str, generation: int, observation: int) -> Reference:
        """Return only live source coordinates for one immutable observation and generation."""
        data = await self.node(id)
        if (
            data.get("observation_id") != observation
            or data["generation"] != generation
            or data["freshness"] != "current"
        ):
            raise ConflictError("The observation changed. Refresh the issue context.")
        ref = next((ref for ref in data["evidence"] if ref["handle"] == handle), None)
        if not ref:
            raise NotFoundError()
        source = Reference.model_validate(ref)
        check = select(Trace.trace_id).where(Trace.project_id == self.project, Trace.trace_id == source.trace_id)
        if source.span_id:
            check = check.join(Span, Span.trace_id == Trace.trace_id).where(Span.span_id == source.span_id)
        if not await self.db.scalar(check):
            raise NotFoundError()
        return source

    async def context(self, issue: UUID, revision: int) -> InvestigationContext:
        """Build a short-lived read-only snapshot, without running a model or copying customer text."""
        await subscription(self.db, self.project)
        item = await IssueRepository(self.reader).detail(issue)
        if item["revision"] != revision:
            raise ConflictError("Issue revision has changed.")

        self.reader.observe_issue(issue, revision)

        async def observation(id):
            data = await self.node(id, filtered=False)
            if data["freshness"] != "current":
                raise ConflictError("Example no longer current.")
            return Observation.model_validate({k: v for k, v in data.items() if k in Observation.model_fields})

        failures = [await observation(id) for id in dict.fromkeys(item["representatives"].values())]
        controls = [await observation(id) for id in item["controls"]]
        now = datetime.now(UTC)
        gaps = [
            "root cause unverified",
            "no approved repository mapping",
            "no historical payload copies",
        ]
        if any(m.get("score") is not None and m.get("risk") is None for o in failures + controls for m in o.metrics):
            gaps.append("uncalibrated scores")
        if not all("commit_sha" in o.deployment for o in failures):
            gaps.append("missing deployment SHA")
        if not controls:
            gaps.append("no comparable passed controls")
        await self.reader.verify()
        return InvestigationContext(
            project_id=self.project,
            issue_id=issue,
            issue_revision=revision,
            snapshot_id=f"{issue}.{revision}.{self.reader.snapshot}",
            as_of=now,
            expires_at=now + timedelta(minutes=10),
            freshness="current",
            workflow=item["workflow"],
            environment=item["environment"],
            status=item["status"],
            assignee_membership_id=item["assignee_membership_id"],
            suspected_issue=item["label"],
            severity=item["severity"],
            cohort={
                "filters": self.reader.view.model_dump(mode="json"),
                "check": item["family"],
                "release_comparison_spec": item["comparison_spec"],
                "release_comparison": item["comparison"],
                "comparison_policy_version": item["comparison_policy_version"],
                "comparison_provider_revision": item["comparison_provider_revision"],
                "time_basis": "source_at",
                "population": item["population"],
            },
            affected=item["affected"],
            eligible=item["eligible"],
            releases=item["releases"],
            representatives=item["representatives"],
            failures=failures,
            controls=controls,
            reviews=item["reviews"],
            gaps=gaps,
            redaction={
                "mode": "references_only",
                "hash": "project_hmac_sha256_128",
                "localization": "deterministic shortlist",
            },
            validation={
                "side_effects": "mock only",
                "expected_outcomes": "self-reported when present",
                "verifier": "unverified",
                "prior_investigations": [],
                "patches": [],
                "reproduction_handles": [f.target_id for f in failures],
            },
        )

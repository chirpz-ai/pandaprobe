"""Sparse, incremental structural clustering. Every query includes project ownership."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import and_, func, select, union_all, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.evals.decisions.schema import MetricVerdict
from app.core.evals.metrics.system_one.metric import METRIC_BITS, RECIPES
from app.core.miner.entities import assess_quality
from app.core.miner.evidence import Evidence
from app.core.miner.grouping import Signature, anchor, nearest, observations, position
from app.core.miner.manifest import unpack_manifest
from app.infrastructure.db.models import (
    MinerFindingModel as Finding,
    MinerIssueModel as Issue,
    MinerMatchModel as Match,
    MinerReviewModel as Review,
    MinerTargetModel as Target,
)
from app.infrastructure.db.repositories.miner_telemetry_repo import issue_event


async def new_anchor(db: AsyncSession, project: UUID, family: str, partition: str, key: str) -> tuple[int, int]:
    """Read a bounded sample from the project PK and recent partition index.

    Called only while publishing a new signature or reviewer split under
    the project fence. The layout does not participate in issue matching.
    """
    base = select(Issue.anchor_x, Issue.anchor_y, Issue.family, Issue.merged_into).where(Issue.project_id == project)
    recent = base.where(Issue.partition == partition).order_by(Issue.last_seen.desc()).limit(48)
    sample = base.order_by(Issue.id).limit(96)
    rows = await db.execute(union_all(recent, sample))
    scope = RECIPES[family].scope
    occupied = {(x, y) for x, y, metric, merged in rows if merged is None and RECIPES[metric].scope == scope}
    return anchor(family, key, occupied)


def _current_member(project: UUID, *, other_than: int | None = None):
    """Ignore a membership immediately after capture, even before the next publication."""
    query = (
        select(Finding.id)
        .join(
            Target,
            and_(
                Target.project_id == Finding.project_id,
                Target.id == Finding.target_id,
                Target.current_id == Finding.assessment_id,
            ),
        )
        .where(Finding.project_id == project, Finding.issue_id == Issue.id, Finding.active.is_(True))
        .correlate(Issue)
    )
    if other_than is not None:
        query = query.where(Finding.target_id != other_than)
    return query.exists()


async def _assign(db: AsyncSession, t: Target, sig: Signature) -> tuple[Issue, float | None]:
    project = t.project_id
    signature = sig.exact
    issue = await db.scalar(select(Issue).where(Issue.project_id == project, Issue.signature == signature))
    distance = 0.0
    # The common exact hit costs one lookup. For a previously matched
    # variant, keep the original assignment even as other issues arrive.
    if issue is None and sig.can_match:
        known = (
            await db.execute(
                select(Issue, Match.distance)
                .join_from(Match, Issue, and_(Issue.project_id == Match.project_id, Issue.id == Match.issue_id))
                .where(Match.project_id == project, Match.signature == signature)
            )
        ).one_or_none()
        if known:
            issue, distance = known
    if issue is None and sig.can_match:
        candidates = list(
            await db.scalars(
                select(Issue)
                .where(
                    Issue.project_id == project,
                    Issue.partition == sig.partition,
                    Issue.merged_into.is_(None),
                    Issue.status.notin_(["dismissed", "split"]),
                    Issue.features["operation"].astext == sig.operation,
                    Issue.features["error"].astext == sig.error,
                    Issue.features["parameter"].astext == sig.parameter,
                    Issue.features["success_claim"].as_boolean() == sig.success_claim,
                    _current_member(project),
                )
                .order_by(Issue.last_seen.desc(), Issue.id)
                .limit(32)
            )
        )
        match = nearest(sig, ((i.id, Signature.model_validate(i.features)) for i in candidates))
        if match:
            key, distance = match
            issue = next(i for i in candidates if i.id == key)
            # Publication and replay both hold the project's policy lock.
            # Store only this noncanonical key, never one mapping per target.
            db.add(Match(project_id=project, signature=signature, issue_id=issue.id, distance=distance))
    if issue is None:
        x, y = await new_anchor(db, project, sig.family, sig.partition, signature)
        stmt = insert(Issue).values(
            project_id=project,
            id=uuid4(),
            partition=sig.partition,
            signature=signature,
            family=sig.family,
            label=sig.label,
            features=sig.model_dump(mode="json"),
            anchor_x=x,
            anchor_y=y,
            first_seen=t.source_at,
            last_seen=t.source_at,
        )
        await db.execute(stmt.on_conflict_do_nothing(constraint="uq_miner_issue_signature"))
        issue = (
            await db.scalars(select(Issue).where(Issue.project_id == project, Issue.signature == signature))
        ).one()
    # A target can be split more than once. Resolve each explicit split
    # before a later whole-group merge. A merge back into a parent must not
    # reapply the same split. The common case is a single indexed lookup.
    visited: set[UUID] = set()
    while issue.id not in visited:
        visited.add(issue.id)
        dest = await db.scalar(
            select(Review.destination)
            .where(
                Review.project_id == project,
                Review.issue_id == issue.id,
                Review.action == "split",
                Review.targets.contains([t.id]),
            )
            .order_by(Review.revision.desc())
            .limit(1)
        )
        if not dest and not issue.merged_into:
            break
        issue = await db.get(Issue, (project, dest or issue.merged_into))
    if issue.merged_into:
        issue = await db.get(Issue, (project, issue.merged_into))
    if not issue.features:
        # An erased group retains its opaque key and moderator decisions only.
        issue.features = sig.model_dump(mode="json")
        issue.label = sig.label
        issue.first_seen = issue.last_seen = t.source_at
    issue.first_seen = min(issue.first_seen, t.source_at)
    issue.last_seen = max(issue.last_seen, t.source_at)
    if issue.status in ("resolved", "mitigated", "awaiting_verification"):
        reviewed_at = await db.scalar(
            select(Review.created_at)
            .where(Review.project_id == project, Review.issue_id == issue.id, Review.action == issue.status)
            .order_by(Review.revision.desc())
            .limit(1)
        )
        # An erased representative can return. Its first post-fix occurrence
        # must still reopen the same issue, unlike a late pre-fix import.
        if reviewed_at is not None and t.source_at > reviewed_at:
            issue.status = "reopened"
            issue_event(db, project, action="reopened")
    elif issue.status == "new" and issue.revision > 1:
        # Source times can tie, arrive out of order, or be corrected. Only
        # another active target establishes a recurrence.
        if await db.scalar(
            select(Issue.id).where(
                Issue.project_id == project, Issue.id == issue.id, _current_member(project, other_than=t.id)
            )
        ):
            issue.status = "recurring"
            issue_event(db, project, action="recurring")
    issue.revision += 1
    return issue, distance


async def refresh_representatives(db: AsyncSession, project: UUID, ids: set[UUID], *, bump: bool = True) -> None:
    """Replace removed examples from active observations without loading any source payload.

    Keep stable opaque issue identities and review decisions after the last
    member disappears. Never use an erased structural example as a candidate.
    """
    keys = list(ids)
    for offset in range(0, len(keys), 512):
        chunk = keys[offset : offset + 512]
        members = (
            select(
                Finding.issue_id,
                Finding.features,
                func.min(Target.source_at).over(partition_by=Finding.issue_id).label("first_at"),
                func.max(Target.source_at).over(partition_by=Finding.issue_id).label("last_at"),
                func.row_number()
                .over(
                    partition_by=Finding.issue_id,
                    order_by=[Finding.distance.asc().nulls_last(), Finding.target_id, Finding.id],
                )
                .label("ordinal"),
            )
            .join(
                Target,
                and_(
                    Target.project_id == Finding.project_id,
                    Target.id == Finding.target_id,
                    Target.current_id == Finding.assessment_id,
                ),
            )
            .where(Finding.project_id == project, Finding.issue_id.in_(chunk), Finding.active.is_(True))
            .subquery()
        )
        survivors = {row.issue_id: row for row in await db.execute(select(members).where(members.c.ordinal == 1))}
        originals = await db.scalars(select(Issue).where(Issue.project_id == project, Issue.id.in_(chunk)))
        for issue in originals:
            alive = survivors.get(issue.id)
            if alive and alive.features:
                representative = Signature.model_validate(alive.features)
                issue.features = alive.features
                issue.label = (
                    representative.label[:240] + " · split" if issue.status == "split" else representative.label
                )
                issue.first_seen, issue.last_seen = alive.first_at, alive.last_at
            else:
                issue.features = {}
                issue.label = "Archived issue"
            if bump:
                issue.revision += 1


async def group(
    db: AsyncSession,
    target: Target,
    verdicts: dict[str, MetricVerdict],
    evidence: Evidence,
    *,
    first_publication: bool = False,
) -> None:
    """Replace only a single target's active contribution within its publication transaction."""
    previous: dict[UUID, list[dict | None]] = {}
    if not first_publication:
        for old_id, old_features in await db.execute(
            update(Finding)
            .where(Finding.project_id == target.project_id, Finding.target_id == target.id, Finding.active.is_(True))
            .values(active=False)
            .returning(Finding.issue_id, Finding.features)
        ):
            previous.setdefault(old_id, []).append(old_features)
    target.quality = assess_quality(verdicts, evidence)
    target.eligible_mask = sum(METRIC_BITS[k] for k, v in verdicts.items() if v.score is not None)
    target.failed_mask = sum(METRIC_BITS[k] for k, v in verdicts.items() if v.passed is False)
    target.primary_issue = None
    center = None
    seen = set()
    changed = set()
    for sig, severity, handles in observations(evidence, verdicts, target.workflow, target.environment):
        issue, distance = await _assign(db, target, sig)
        if (issue.id, sig.family) in seen:
            continue
        seen.add((issue.id, sig.family))
        if not target.primary_issue:
            target.primary_issue = issue.id
            center = (issue.anchor_x, issue.anchor_y)
        features = sig.model_dump(mode="json")
        if issue.features in previous.get(issue.id, ()) and issue.features != features:
            changed.add(issue.id)
        db.add(
            Finding(
                project_id=target.project_id,
                target_id=target.id,
                assessment_id=target.current_id,
                issue_id=issue.id,
                metric=sig.family,
                severity=severity,
                handles=handles,
                observed_at=target.source_at,
                distance=distance,
                features=features,
            )
        )
    target.x, target.y = position(target.id, target.quality, center)
    changed.update(set(previous) - {issue_id for issue_id, _ in seen})
    if changed:
        await db.flush()
        await refresh_representatives(db, target.project_id, changed)


async def reclassify(db: AsyncSession, limit: int = 16) -> int:
    """Reapply revised thresholds from retained slots, independent of egress and billing."""
    from app.core.evals.decisions.schema import Bundle
    from app.core.evals.decisions.scoring import score_bundle, unpack
    from app.core.evals.metrics.system_one.schema import Projection
    from app.core.miner.policy import Policy
    from app.infrastructure.db.models import (
        MinerAssessmentModel as Assessment,
        MinerEvidenceModel as Binding,
        MinerPolicyModel as Miner,
        MinerSpecModel as Spec,
    )
    from app.infrastructure.db.repositories.miner_repo import invalidate

    miner = await db.scalar(
        select(Miner)
        .where(Miner.projection_after.is_not(None))
        .order_by(Miner.updated_at)
        .limit(1)
        .with_for_update(skip_locked=True, key_share=True)
    )
    if not miner:
        return 0
    policy = Policy.model_validate(miner.policy)
    rows = (
        await db.execute(
            select(Target, Binding, Assessment, Spec)
            .select_from(Target)
            .join(
                Binding,
                (Binding.project_id == Target.project_id)
                & (Binding.target_id == Target.id)
                & (Binding.assessment_id == Target.current_id)
                & (Binding.generation == Target.generation),
            )
            .join(
                Assessment,
                (Assessment.project_id == Target.project_id)
                & (Assessment.target_id == Target.id)
                & (Assessment.id == Target.current_id),
            )
            .join(Spec, (Spec.project_id == Target.project_id) & (Spec.revision == Assessment.spec))
            .where(
                Target.project_id == miner.project_id,
                Target.id > miner.projection_after,
                Target.policy_version < miner.policy_version,
            )
            .order_by(Target.id)
            .limit(limit)
            .with_for_update(of=Target)
        )
    ).all()
    for target, ref, assessment, spec in rows:
        bundle = Bundle.model_validate(spec.spec)
        verdicts = score_bundle(
            bundle, unpack(bundle, assessment.slots), policy.thresholds, tool_match=assessment.tool_match
        )
        projection = Projection(bundle, "", ref.skipped, 0, assessment.tool_match)
        evidence = Evidence(projection, unpack_manifest(ref.manifest), ref.diagnostics, ref.path, [])
        await group(db, target, verdicts, evidence)
        target.policy_version = miner.policy_version
        ref.thresholds = policy.thresholds
        miner.projection_after = target.id
        await invalidate(db, miner.project_id, target.id, kind=target.kind, source_at=target.source_at)
    if len(rows) < limit:
        miner.projection_after = None
    return len(rows)

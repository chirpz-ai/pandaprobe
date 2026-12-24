"""Ranked issue views, matched controls and audited structural overrides."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import and_, func, select, tuple_, update
from sqlalchemy.orm import aliased

from app.core.evals.metrics.system_one.metric import METRIC_BITS
from app.core.miner.grouping import fingerprint, interval
from app.core.miner.views import InboxLane, Review, cursor, resume
from app.infrastructure.db.models import (
    MembershipModel as Membership,
    MinerAssessmentModel as A,
    MinerFindingModel as F,
    MinerIssueModel as Issue,
    MinerReviewModel as Feedback,
    MinerTargetModel as T,
    ProjectModel as Project,
)
from app.infrastructure.db.repositories import miner_facets_repo
from app.infrastructure.db.repositories.miner_grouping_repo import new_anchor, refresh_representatives
from app.infrastructure.db.repositories.miner_inbox_repo import ranking
from app.infrastructure.db.repositories.miner_releases_repo import ReleaseHistory
from app.infrastructure.db.repositories.miner_repo import MinerRepository, invalidate_hours
from app.infrastructure.db.repositories.miner_telemetry_repo import issue_event
from app.infrastructure.db.repositories.miner_views_repo import MinerViews, active_membership
from app.registry.exceptions import ConflictError, NotFoundError, ValidationError


class IssueRepository:
    """Use the active contribution of each observation once, including after replays."""

    def __init__(self, reader: MinerViews):
        self.reader = reader
        self.db = reader.db
        self.project = reader.project

    async def ranked(
        self, limit: int, after: str | None = None, id: UUID | None = None, *, lane: InboxLane = "active"
    ) -> dict:
        """Return one ranked page with exact, compatible assessed denominators and recent changes."""
        scope = self.reader.snapshot + "issues/" + lane
        seek = resume(after, scope, 2)
        stmt, rank = await ranking(self.reader, id, lane)
        if seek:
            try:
                if type(seek[0]) is not int or not 0 <= seek[0] < 2**63:
                    raise ValueError
                stmt = stmt.where(tuple_(rank, Issue.id) < (seek[0], UUID(seek[1])))
            except (TypeError, ValueError, AttributeError):
                raise ValidationError("Invalid ranking cursor.") from None
        rows = (await self.db.execute(stmt.order_by(rank.desc(), Issue.id.desc()).limit(limit + 1))).all()
        if not rows:
            return {"items": [], "cursor": None, "snapshot": self.reader.snapshot}
        examples = {
            r.id: r
            for r in await self.db.execute(
                select(T.id, T.x, T.y, T.primary_issue).where(
                    T.project_id == self.project, T.id.in_([r.example for r in rows[:limit]])
                )
            )
        }
        items = []
        for row in rows[:limit]:
            issue = row[0]
            eligible = int(row.eligible)
            affected = int(row.affected)
            example = examples.get(row.example)
            if not example:
                raise ConflictError("Issue membership changed. Refresh the view.")
            items.append(
                dict(
                    id=issue.id,
                    label=issue.label,
                    family=issue.family,
                    status=issue.status,
                    assignee_membership_id=issue.assignee_membership_id,
                    revision=issue.revision,
                    severity=row.severity,
                    rank=row.rank,
                    affected=affected,
                    eligible=eligible,
                    population=int(row.population),
                    rate=affected / eligible if eligible else None,
                    interval=interval(affected, eligible),
                    first_seen=row.first_seen,
                    last_seen=row.last_seen,
                    localized=int(row.localized),
                    high_impact_singleton=affected == 1 and row.severity == 3,
                    trend=dict(
                        hours=row.window_hours,
                        end=row.window_end,
                        recent_eligible=int(row.eligible_recent),
                        recent_affected=int(row.affected_recent),
                        prior_eligible=int(row.eligible_prior),
                        prior_affected=int(row.affected_prior),
                        excess=row.excess,
                    ),
                    workflow=row.workflow,
                    environment=row.environment,
                    anchor=[issue.anchor_x, issue.anchor_y],
                    focus_position=[example.x, example.y] if example.primary_issue != issue.id else None,
                    example=row.example,
                    group_version=issue.group_version,
                )
            )
        token = cursor(scope, rows[limit - 1].rank, str(rows[limit - 1][0].id)) if len(rows) > limit else None
        return dict(items=items, cursor=token, snapshot=self.reader.snapshot)

    async def detail(self, id: UUID) -> dict:
        """Give one issue's direct examples, matching evidence, controls and comparable release cohorts."""
        result = await self.ranked(1, id=id)
        if not result["items"]:
            raise NotFoundError()
        item = result["items"][0]
        issue = await self.db.get(Issue, (self.project, id))
        projected = await miner_facets_repo.examples(self.reader, id)
        if projected:
            central, severe, outlier = projected
        else:
            symptoms = (
                select(T.id, F.distance, F.severity, T.source_at)
                .join(F, and_(F.project_id == T.project_id, F.target_id == T.id, F.assessment_id == T.current_id))
                .where(*self.reader.filters(), F.issue_id == id, F.active.is_(True))
                .cte("symptoms")
            )
            # Resolve all three examples from one join, scoped before ordering.
            s = symptoms.c

            def first(*order):
                return select(s.id).order_by(*order).limit(1).scalar_subquery()

            central, severe, outlier = (
                await self.db.execute(
                    select(
                        first(s.distance, s.id),
                        first(s.severity.desc(), s.source_at.desc(), s.id),
                        first(s.distance.desc(), s.id.desc()),
                    )
                )
            ).one()
        match = await self.db.get(T, central)
        basis = (
            await self.db.get(A, match.current_id)
            if match and match.project_id == self.project and match.current_id
            else None
        )
        if not basis or basis.project_id != self.project:
            raise ConflictError("Evidence changed during retrieval.")
        releases = ReleaseHistory(self.reader, id, match, basis, METRIC_BITS[item["family"]])
        controls = await releases.controls()
        history, comparison = await releases.timeline()
        reviews = list(
            await self.db.scalars(
                select(Feedback)
                .where(Feedback.project_id == self.project, Feedback.issue_id == id)
                .order_by(Feedback.created_at.desc())
                .limit(20)
            )
        )
        return {
            **item,
            "snapshot": self.reader.snapshot,
            "features": issue.features,
            "representatives": {"central": central, "severe": severe, "outlier": outlier},
            "controls": controls,
            "releases": history,
            "comparison_spec": basis.spec,
            "excess_flags": comparison.excess_flags,
            "comparison": comparison.model_dump(mode="json"),
            "comparison_policy_version": match.policy_version,
            "comparison_provider_revision": basis.provider_revision,
            "reviews": [
                {
                    "action": r.action,
                    "reason": r.reason,
                    "revision": r.revision,
                    "at": r.created_at,
                    "actor_id": r.actor_id,
                    "assignee_membership_id": r.assignee_membership_id,
                }
                for r in reviews
            ],
        }

    async def review(self, id: UUID, body: Review, key: str, actor: UUID) -> dict:
        """Audit reviewer overrides, moving current memberships while preserving original observations."""
        repo = MinerRepository(self.db, self.project)
        # Lock a membership before the policy or issue. Removal takes the
        # same locks in this order and can never be undone by a late review.
        assignee = None
        if body.assignee_membership_id:
            assignee = await self.db.scalar(
                select(Membership.id)
                .join(Project, Project.org_id == Membership.org_id)
                .where(Project.id == self.project, Membership.id == body.assignee_membership_id)
                .with_for_update(of=Membership, read=True, key_share=True)
            )
        miner = await repo.policy(lock=True)
        attrs = {"issue_id": str(id), **body.model_dump(mode="json")}
        if not body.assignee_membership_id:
            # Existing review idempotency fingerprints predate assignment.
            attrs.pop("assignee_membership_id")
        fp, replay = await repo.receipt(key, actor, "review", attrs)
        if replay is not None:
            return replay
        source = await self.db.get(Issue, (self.project, id), with_for_update=True)
        if not source or not miner or source.merged_into:
            raise NotFoundError()
        if source.revision != body.expected_revision:
            raise ConflictError("The issue changed. Refresh before reviewing.")
        dest = None
        if body.action == "assign":
            if not assignee:
                raise ValidationError("Choose a current member of this organization.")
            if assignee == source.assignee_membership_id:
                raise ConflictError("This member already owns the issue.")
            source.assignee_membership_id = assignee
        elif body.action == "unassign":
            if not source.assignee_membership_id:
                raise ConflictError("This issue is already unassigned.")
            source.assignee_membership_id = None
        elif body.action == "merge":
            dest = await self.db.get(Issue, (self.project, body.destination), with_for_update=True)
            if not dest or dest.merged_into or dest.id == id or dest.partition != source.partition:
                raise ValidationError("Choose another compatible issue in this project.")
            source.merged_into = dest.id
            source.status = "merged"
            dest.first_seen = min(source.first_seen, dest.first_seen)
            dest.last_seen = max(source.last_seen, dest.last_seen)
            dest.revision += 1
            await self.db.execute(
                update(Issue)
                .where(Issue.project_id == self.project, Issue.merged_into == id)
                .values(merged_into=dest.id)
            )
        elif body.action == "split":
            selected = set(body.targets)
            ids = set(
                await self.db.scalars(
                    select(T.id).where(T.project_id == self.project, T.id.in_(selected), active_membership(id))
                )
            )
            if ids != selected or not await self.db.scalar(
                select(T.id).where(T.project_id == self.project, T.id.notin_(selected), active_membership(id)).limit(1)
            ):
                raise ValidationError("Select a strict subset of current issue members.")
            dest_id = uuid4()
            signature = fingerprint(source.signature, str(dest_id))
            x, y = await new_anchor(self.db, self.project, source.family, source.partition, signature)
            dest = Issue(
                project_id=self.project,
                id=dest_id,
                signature=signature,
                partition=source.partition,
                family=source.family,
                label=source.label[:240] + " · split",
                features=source.features,
                anchor_x=x,
                anchor_y=y,
                first_seen=source.first_seen,
                last_seen=source.last_seen,
                status="split",
            )
            self.db.add(dest)
            await self.db.flush()
        else:
            source.status = {
                "confirm": "confirmed",
                "dismiss": "dismissed",
                "mute": "muted",
                "reopen": "reopened",
            }.get(body.action, body.action)
        if dest:
            rows = [F.project_id == self.project, F.issue_id == id, F.active.is_(True)]
            nodes = [T.project_id == self.project, T.primary_issue == id]
            if body.action == "split":
                rows.append(F.target_id.in_(body.targets))
                nodes.append(T.id.in_(body.targets))
            # Include secondary memberships as well as primary map points.
            # Restrict invalidation to source hours containing a changed finding.
            affected = (
                select(T.project_id, T.kind, func.date_trunc("hour", T.source_at, "UTC"))
                .join(F, and_(F.project_id == T.project_id, F.target_id == T.id, F.assessment_id == T.current_id))
                .where(*rows)
                .distinct()
            )
            await invalidate_hours(self.db, affected)
            other = aliased(F)
            duplicate = (
                select(other.id)
                .where(
                    other.project_id == self.project,
                    other.issue_id == dest.id,
                    other.active.is_(True),
                    other.target_id == F.target_id,
                    other.metric == F.metric,
                )
                .exists()
            )
            await self.db.execute(
                update(F).where(*rows, duplicate).values(active=False).execution_options(synchronize_session=False)
            )
            await self.db.execute(update(F).where(*rows).values(issue_id=dest.id))
            await self.db.execute(
                update(T)
                .where(*nodes)
                .values(
                    primary_issue=dest.id,
                    x=T.x + (dest.anchor_x - source.anchor_x),
                    y=T.y + (dest.anchor_y - source.anchor_y),
                )
            )
            await self.db.flush()
            await refresh_representatives(self.db, self.project, {source.id, dest.id}, bump=False)
        source.revision += 1
        opposite = {"confirm": "dismiss", "dismiss": "confirm"}
        reversal = False
        if body.action in opposite:
            previous = await self.db.scalar(
                select(Feedback.action)
                .where(
                    Feedback.project_id == self.project, Feedback.issue_id == id, Feedback.action.in_(list(opposite))
                )
                .order_by(Feedback.revision.desc())
                .limit(1)
            )
            reversal = previous == opposite[body.action]
        issue_event(self.db, self.project, action=body.action, reversal=reversal)
        self.db.add(
            Feedback(
                project_id=self.project,
                issue_id=id,
                actor_id=actor,
                action=body.action,
                reason=body.reason,
                assignee_membership_id=assignee,
                destination=dest.id if dest else None,
                targets=list(body.targets),
                revision=source.revision,
            )
        )
        response = {
            "id": str(id),
            "revision": source.revision,
            "status": source.status,
            "assignee_membership_id": str(source.assignee_membership_id) if source.assignee_membership_id else None,
            "destination": str(dest.id) if dest else None,
        }
        await repo.record(key, actor, "review", fp, miner.version, attrs, response)
        return response

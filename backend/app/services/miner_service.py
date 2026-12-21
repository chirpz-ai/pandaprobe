"""One-time activation, project controls and separately priced history operations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.miner.entities import HistoryRequest
from app.core.miner.forecast import estimate_id
from app.core.miner.policy import Mutation, Policy, State, consent_current, transition
from app.infrastructure.db.models import (
    MinerBackfillModel as Backfill,
    MinerMeterModel as Meter,
    MinerPolicyModel,
    MinerTargetModel as Target,
    SubscriptionModel,
)
from app.infrastructure.db.repositories.miner_repo import MinerRepository, subscription, update_queued
from app.registry.exceptions import ConflictError, NotFoundError, ValidationError
from app.registry.settings import settings


class MinerService:
    """Orchestrate idempotent administrative commands under the project fence."""

    def __init__(self, db: AsyncSession, project: UUID):
        self.db = db
        self.project = project
        self.repo = MinerRepository(db, project)

    async def status(
        self, record: MinerPolicyModel | None = None, *, terms: tuple[SubscriptionModel, dict] | None = None
    ) -> dict:
        """Report state and outstanding authorized work without exposing provider credentials."""
        miner = record or await self.repo.policy()
        state = State(miner.state) if miner else State.DISABLED
        reason = miner.reason if miner else None
        retry_at = miner.retry_at if miner else None
        requires_approval = False
        if miner and miner.activated_at:
            sub, pricing = terms or await subscription(self.db, self.project)
            requires_approval = not consent_current(miner.consent, sub.plan, pricing)
        deferred, oldest = 0, None
        if state in (State.RUNNING, State.LIMITED):
            deferred, temporary, refill, oldest = await self.repo.deferred(capped=reason == "project_cap")
            if state == State.RUNNING and temporary:
                state, reason, retry_at = State.LIMITED, temporary, refill
        return dict(
            state=state,
            version=miner.version if miner else 0,
            policy_version=miner.policy_version if miner else 0,
            policy=Policy.model_validate(miner.policy).model_dump(mode="json") if miner and miner.policy else None,
            activated_at=miner.activated_at.isoformat() if miner and miner.activated_at else None,
            since=miner.since.isoformat() if miner and miner.since else None,
            gap_start=miner.gap_start.isoformat() if miner and miner.gap_start else None,
            reason=reason,
            retry_at=retry_at.isoformat() if retry_at else None,
            deferred=deferred,
            oldest_deferred_at=oldest.isoformat() if oldest else None,
            pending=await self.repo.pending() if miner else 0,
            requires_approval=requires_approval,
            recomputing=bool(miner and miner.projection_after is not None),
        )

    async def mutate(self, action: str, command: Mutation, key: str, actor: UUID) -> dict:
        """Compare-and-swap the effective policy. Ordinary resume never buys a backlog."""
        sub, pricing = await subscription(self.db, self.project, lock=action not in ("stop", "pause"))
        miner = await self.repo.policy(lock=True, create=action == "start")
        if miner is None:
            raise ConflictError("Activate Miner first.")
        payload = command.model_dump(mode="json")
        fp, replay = await self.repo.receipt(key, actor, action, payload)
        if replay is not None:
            return replay
        if command.expected_version != miner.version:
            raise ConflictError("Miner changed. Refresh before submitting again.")
        pending = await self.repo.pending()
        state, drain_to = transition(State(miner.state), action, pending)
        now = datetime.now(UTC)
        if action == "configure" or not miner.activated_at:
            if command.policy is None or command.consent is None:
                raise ValidationError("Accept the current data sharing policy, event pricing and project cap.")
            if pending:
                raise ConflictError("Pause and drain outstanding requests before changing policy.")
            maximum = settings.miner_throughput(sub.org_id).requests_per_minute
            proposed = command.policy.with_default_rate(maximum)
            if proposed.requests_per_minute > maximum:
                raise ValidationError(f"Choose at most {maximum} requests per minute for this organization.")
            if command.estimate_id != estimate_id(self.project, proposed, sub.plan, pricing, sub.current_period_end):
                raise ConflictError("Preview the current project settings and billing terms before approving.")
            new_policy = proposed.model_dump(mode="json")
            if miner.activated_at:
                previous = Policy.model_validate(miner.policy).model_dump(mode="json")
                if previous["thresholds"] != new_policy["thresholds"]:
                    miner.projection_after = 0
                scope = {k for k in new_policy if previous.get(k) != new_policy[k]} - {
                    "cap",
                    "uncapped",
                    "requests_per_minute",
                    "thresholds",
                }
                renewed = not consent_current(miner.consent, sub.plan, pricing)
                if renewed and state == State.ERROR and miner.reason == "consent_required":
                    # A fresh approval preserves the gap until explicit resume.
                    state = State.PAUSED
                if renewed or scope or miner.state == State.LIMITED:
                    await self.repo.abandon()
                    miner.since = now
                else:
                    await self.db.execute(
                        update(Backfill)
                        .where(Backfill.project_id == self.project, Backfill.status.in_(["active", "queued"]))
                        .values(policy_version=miner.policy_version + 1)
                    )
            miner.policy = new_policy
            miner.policy_version += 1
            miner.consent = {**command.consent.model_dump(), "pricing": pricing, "plan": sub.plan.value}
            if state == State.LIMITED:
                state = State.RUNNING
                miner.since = now
            if not miner.activated_at:
                miner.activated_at = now
        elif command.policy is not None or command.consent is not None or command.estimate_id is not None:
            raise ValidationError("Change configuration through the conditional settings endpoint.")
        if state == State.RUNNING:
            if not consent_current(miner.consent, sub.plan, pricing):
                raise ConflictError(
                    "Review and accept current data sharing and pricing in Miner settings before resuming."
                )
            meter = await self.db.get(Meter, (self.project, sub.current_period_start))
            cap = miner.policy["cap"]
            if meter and cap is not None and meter.reserved + meter.traces + meter.sessions >= cap:
                state = State.LIMITED
                miner.reason = "project_cap"
                miner.retry_at = sub.current_period_end
        if action in ("start", "resume"):
            if miner.state == State.ERROR:
                # An interrupted queue needs explicit catch-up consent after repair.
                await self.repo.abandon()
            miner.since = now
        elif action in ("stop", "pause"):
            miner.gap_start = now
            await self.repo.abandon()
        miner.state = state
        miner.drain_to = drain_to
        miner.actor_id = actor
        if state != State.LIMITED:
            miner.reason = miner.retry_at = None
        miner.version += 1
        await self.db.flush()
        response = await self.status(miner, terms=(sub, pricing))
        await self.repo.record(
            key, actor, action, fp, miner.version, {**payload, "effective_consent": miner.consent}, response
        )
        return response

    async def history(self, id: UUID) -> dict:
        """Load a bounded progress response under the current project."""
        row = await self.db.get(Backfill, (self.project, id))
        if not row:
            raise NotFoundError()
        return self._job(row)

    @staticmethod
    def _job(row: Backfill) -> dict:
        return {
            "id": str(row.id),
            "status": row.status,
            "fresh": row.fresh,
            "origin": row.origin,
            "kind": row.kind,
            "limit": row.event_limit,
            "enqueued": row.enqueued,
            "completed": row.completed,
            "start": row.start.isoformat(),
            "end": row.end.isoformat(),
        }

    async def jobs(self) -> list[dict]:
        """Keep recent history authorizations accessible across page reloads."""
        rows = await self.db.scalars(
            select(Backfill)
            .where(Backfill.project_id == self.project)
            .order_by(Backfill.status.in_(["active", "queued"]).desc(), Backfill.created_at.desc())
            .limit(20)
        )
        return [self._job(row) for row in rows]

    async def backfill(self, request: HistoryRequest, key: str, actor: UUID) -> dict:
        """Require bounded explicit consent for any historical operation, including catch-up."""
        sub, pricing = await subscription(self.db, self.project, lock=True)
        miner = await self.repo.policy(lock=True)
        payload = request.model_dump(mode="json")
        fp, replay = await self.repo.receipt(key, actor, "backfill", payload)
        if replay is not None:
            return replay
        if not miner or miner.state != State.RUNNING or miner.version != request.expected_version:
            raise ConflictError("A running Miner with the expected version is required.")
        policy = Policy.model_validate(miner.policy)
        if (
            not policy.names(request.kind)
            or request.end > datetime.now(UTC)
            or request.end <= request.start
            or request.end - request.start > timedelta(days=366)
            or (
                request.origin == "catch_up"
                and (not miner.gap_start or request.start < miner.gap_start or request.end > miner.since)
            )
        ):
            raise ValidationError("Invalid backfill scope or time range.")
        if not consent_current(miner.consent, sub.plan, pricing):
            raise ConflictError("Review and accept current data sharing and pricing in Miner settings.")
        if request.estimate_id != estimate_id(
            self.project, policy, sub.plan, pricing, sub.current_period_end, request
        ):
            raise ConflictError("Preview this history window, scope and maximum charge before approving.")
        row = Backfill(
            project_id=self.project,
            policy_version=miner.policy_version,
            **request.model_dump(exclude={"expected_version", "accepted", "estimate_id"}),
        )
        self.db.add(row)
        await self.db.flush()
        response = await self.history(row.id)
        await self.repo.record(key, actor, "backfill", fp, miner.version, payload, response)
        return response

    async def cancel(self, id: UUID, key: str, actor: UUID) -> dict:
        """Abandon queued history work. Already dispatched requests can settle."""
        miner = await self.repo.policy(lock=True)
        payload = {"id": str(id)}
        fp, replay = await self.repo.receipt(key, actor, "cancel", payload)
        if replay is not None:
            return replay
        row = await self.db.get(Backfill, (self.project, id), with_for_update=True)
        if not row or not miner:
            raise NotFoundError()
        if row.status in ("active", "queued"):
            row.status = "cancelled"
            await update_queued(
                self.db,
                update(Target)
                .where(Target.project_id == self.project, Target.backfill_id == id, Target.authorized_at.is_(None))
                .values(
                    due_at=None,
                    lease=None,
                    expires_at=None,
                    backfill_id=None,
                    origin="live",
                    reason=case((Target.current_id.is_not(None), Target.reason), else_="history cancelled"),
                    quality=case((Target.current_id.is_not(None), Target.quality), else_="unavailable"),
                    first_dirty=None,
                ),
            )
        response = await self.history(id)
        await self.repo.record(key, actor, "cancel", fp, miner.version, payload, response)
        return response

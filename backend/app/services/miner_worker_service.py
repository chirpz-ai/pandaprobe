"""Dedicated continuous scan service. No provider call holds a database connection."""

from __future__ import annotations

import asyncio
import random
import time
from array import array
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID
from weakref import WeakValueDictionary

from redis.exceptions import RedisError
from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.evals.decisions.schema import Bundle, DecisionResponse
from app.core.evals.decisions.scoring import pack, score_bundle, unpack
from app.core.miner.entities import Claim, Scan, identify
from app.core.miner.evidence import Evidence, project_evidence
from app.core.miner.grouping import position
from app.core.miner.manifest import pack_manifest
from app.core.miner.policy import Policy, Quality, State, consent_current
from app.core.traces.entities import Trace
from app.infrastructure.db.models import (
    DecisionAttemptModel as Attempt,
    MinerAssessmentModel as Assessment,
    MinerBackfillModel as Backfill,
    MinerEvidenceModel as Binding,
    MinerMeterModel as Meter,
    MinerPolicyModel,
    MinerSpecModel as Spec,
    MinerTargetModel as Target,
    UsageRecordModel as Record,
)
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_dispatch_repo import blocked, dispatch_fence
from app.infrastructure.db.repositories.miner_grouping_repo import group
from app.infrastructure.db.repositories.miner_repo import PeriodTransition, subscription
from app.infrastructure.db.repositories.miner_telemetry_repo import project_ref
from app.infrastructure.db.repositories.miner_work_repo import (
    MinerWorkRepository,
    clear_lease,
    current,
    evidence_batches,
    expire_claim,
    finish,
    locked_target,
    prior_scan,
)
from app.infrastructure.llm.decisions import DecisionError, check_configuration, price_revision
from app.infrastructure.llm.providers import resolve_model_string
from app.infrastructure.redis.miner import MAX_DISPATCH_DELAY, RateLimiter
from app.logging import logger
from app.registry.exceptions import AuthorizationError, ConflictError
from app.registry.settings import settings


class MinerWorker:
    """Reserve, authorize, infer and conditionally publish using independent transactions."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        limiter: RateLimiter,
        *,
        provider: Callable[[str, Bundle], Awaitable[DecisionResponse]],
    ):
        self.factory = factory
        self.work = MinerWorkRepository(factory)
        self.limiter = limiter
        self.provider = provider
        self.stopping = False
        self._active: set[asyncio.Task[None]] = set()
        self.slots_full_since: float | None = None
        self._writes: WeakValueDictionary[UUID, asyncio.Lock] = WeakValueDictionary()

    def _release_slot(self, task: asyncio.Task[None]) -> None:
        """Any completion breaks continuous saturation, even if the slot immediately refills."""
        self.slots_full_since = None
        self._active.discard(task)

    def _write_turn(self, project: UUID) -> asyncio.Lock:
        """Queue local writers before pool checkout, never during external inference.

        Every write still takes its PostgreSQL fence across replicas. The
        process-local FIFO avoids a busy project occupying the entire pool
        with waiters for the same row. Idle projects leave no retained locks.
        """
        lock = self._writes.get(project)
        if lock is None:
            self._writes[project] = lock = asyncio.Lock()
        return lock

    @property
    def idle_delay(self) -> float:
        """Recheck skipped policy rows sooner while this process is writing."""
        return 0.15 if self._active else 1.0

    async def run_once(self, limit: int | None = None) -> int:
        """Wait for one bounded batch. Useful for drains and deterministic replays."""
        async with asyncio.TaskGroup() as tasks:
            return await self.fill_slots(tasks, limit)

    async def fill_slots(self, tasks: asyncio.TaskGroup, limit: int | None = None) -> int:
        """One producer per replica. Refill open slots without waiting for the slowest request.

        Use a single owning task group across iterations so shutdown drains
        every authorized operation. A timeout returns control for heartbeats.
        Never hold a database session or a raw projection while waiting for
        capacity. Briefly coalesce closely spaced completions for bulk reads.
        """
        capacity = settings.MINER_WORKER_CONCURRENCY
        if len(self._active) >= capacity and not self.stopping:
            await asyncio.wait(self._active, timeout=1, return_when=asyncio.FIRST_COMPLETED)
        if 0 < capacity - len(self._active) < max(1, capacity // 4):
            await asyncio.sleep(0.015)
        room = capacity - len(self._active)
        if self.stopping or room <= 0:
            return 0
        claims = await self.work.claim(min(room, limit) if limit is not None else room)
        for batch in evidence_batches(claims, settings.MINER_EVIDENCE_BATCH_BYTES):
            sources = await self.work.load(batch)
            for c in batch:
                if c.target_id not in sources:
                    continue
                try:
                    target, evidence = self.prepare(c, *sources.pop(c.target_id))
                    task = tasks.create_task(self._safe_process(c, target, evidence))
                    self._active.add(task)
                    if len(self._active) == capacity:
                        self.slots_full_since = time.monotonic()
                    task.add_done_callback(self._release_slot)
                except Exception as exc:
                    logger.error(
                        "miner_projection_interrupted", project_ref=project_ref(c.project_id), error=type(exc).__name__
                    )
        return len(claims)

    async def _safe_process(self, c: Claim, target: Target, evidence: Evidence | None) -> None:
        try:
            await self.process(c, target, evidence)
        except Exception as exc:
            # SQL and HTTP exception text can include source data. Recovery fences the lease.
            logger.error("miner_scan_interrupted", project_ref=project_ref(c.project_id), error=type(exc).__name__)

    @staticmethod
    def prepare(c: Claim, t: Target, traces: list[Trace], oversized: bool) -> tuple[Target, Evidence | None]:
        """Compile a small outbound state and release all raw trace objects."""
        if not settings.miner_digest_ready() or not current(c, t, datetime.now(UTC)):
            return t, None
        evidence = project_evidence(
            traces,
            c.kind,
            c.policy,
            model=resolve_model_string(settings.EVAL_DECISION_MODEL),
            secret=settings.MINER_DIGEST_KEY,
            oversized=oversized,
            trace_budget=settings.MINER_TRACE_TOKENS,
            session_budget=settings.MINER_SESSION_TOKENS,
        )
        # The five-minute upper bound may precede the full quiet period.
        # Preserve that fact separately from inference identity.
        if c.kind == "trace" and t.first_dirty and t.origin == "live":
            cutoff = t.first_dirty + timedelta(minutes=5)
            evidence.provisional = (
                cutoff <= datetime.now(UTC) < t.changed_at + timedelta(seconds=c.policy.trace_quiet_seconds)
            )
        return t, evidence

    async def process(self, c: Claim, t: Target, evidence: Evidence | None) -> None:
        """Reuse equivalent distributions before reserving usage."""
        if not current(c, t, datetime.now(UTC)):
            await self.defer(c, "superseded", skip=True)
            return
        if evidence is None:
            await self.defer(c, "digest_key_missing", permanent=True)
            return
        if evidence.closure == "inferred":
            # A close signal only counts on the newest visible task. Tied
            # timestamps, concurrent arrivals or history jobs can wake a row
            # early. Recheck the actual ordered turns before reuse or billing.
            remaining = t.changed_at + timedelta(seconds=c.policy.session_quiet_seconds) - datetime.now(UTC)
            if remaining > timedelta(0):
                await self.defer(c, "awaiting session inactivity", delay=remaining.total_seconds())
                return
        projection = evidence.projection
        if not projection.bundle:
            await self.defer(
                c,
                "stalled task"
                if evidence.reason == "unfinished task" and c.kind == "trace"
                else evidence.reason or next(iter(projection.skipped.values()), "no applicable checks"),
                skip=True,
                local=evidence,
            )
            return
        digest = evidence.inference_digest(settings.MINER_DIGEST_KEY, c.project_id)
        fresh, intent, cached = False, t.intent, None
        # Publication writes scan_id atomically with the first assessment.
        # Capture clears current_id on edits but retains that scan identity.
        if t.backfill_id or t.scan_id:
            async with self.factory.begin() as db:
                if t.backfill_id:
                    job = await db.get(Backfill, (c.project_id, t.backfill_id))
                    fresh = bool(job and job.fresh)
                    if fresh:
                        intent = str(t.backfill_id)
                if t.scan_id:
                    cached = await db.scalar(
                        select(Assessment).where(
                            Assessment.project_id == c.project_id,
                            Assessment.target_id == t.id,
                            Assessment.intent == intent,
                            Assessment.spec == projection.bundle.revision,
                            Assessment.digest == digest,
                        )
                    )
        scan = identify(
            project=c.project_id,
            secret=settings.MINER_DIGEST_KEY,
            kind=t.kind,
            source=str(t.trace_id or t.conversation_id),
            intent=intent,
            turns=evidence.turns,
            previous_turns=t.turn_ids,
            last_scan_id=None if fresh else t.scan_id,
            last_scan=t.last_scan,
            now=datetime.now(UTC),
            reopens=t.reopens,
            corrections=t.corrections,
            max_reopens=c.policy.max_reopens,
            max_corrections=settings.MINER_MAX_CORRECTIONS,
            window=settings.MINER_CORRECTION_SECONDS,
        )
        # A move can restore the exact membership of a previously published
        # session. Recover its correction budget before considering a reopen.
        prior = None
        scan_id = cached.scan_id if cached else scan.id
        if t.scan_id != scan_id and (cached or (not fresh and t.kind == "session" and t.reopens)):
            async with self.factory.begin() as db:
                prior = await prior_scan(db, c, scan_id)
            if cached and not prior:
                await self.defer(c, "missing settlement", skip=True, stale=True)
                return
        if cached:
            await self.publish(c, evidence, digest, Scan(scan_id, False, False, prior=prior), cached=cached)
            return
        if prior:
            scan = prior.correct(
                scan_id, datetime.now(UTC), settings.MINER_MAX_CORRECTIONS, settings.MINER_CORRECTION_SECONDS
            )
        if scan.reason:
            await self.defer(c, scan.reason, skip=True, stale=True)
            return
        try:
            check_configuration(projection.bundle.model)
        except DecisionError as exc:
            await self.defer(c, exc.code, delay=30, permanent=True)
            return
        bundle = projection.bundle.revision
        # Reserve capacity only when this project can enter the database
        # fence. The lock is released before the provider is invoked.
        async with self._write_turn(c.project_id):
            dispatch_by = time.monotonic() + MAX_DISPATCH_DELAY
            permit = await self.limiter.acquire(c, projection.estimated_tokens, bundle)
            if not permit.reason:
                authorized = False
                try:
                    authorized = await self.authorize(c, evidence, scan)
                    # The SQL fence can wait for another replica. A delayed
                    # commit must not turn an aged permit into a new call.
                    if authorized and time.monotonic() > dispatch_by:
                        authorized = False
                        await self._return_unsent(c, scan)
                finally:
                    if not authorized:
                        try:
                            await self.limiter.cancel(c, projection.estimated_tokens, bundle)
                        except (RedisError, TimeoutError, OSError):
                            logger.warning("miner_unsent_permit_not_refunded", project_ref=project_ref(c.project_id))
                if not authorized:
                    return
        if permit.reason:
            await self.defer(c, permit.reason, delay=permit.delay)
            return
        start = time.monotonic()
        result = None
        error = None
        try:
            result = await self.provider(projection.state, projection.bundle)
        except DecisionError as exc:
            error = exc
        except (TimeoutError, OSError):
            error = DecisionError("timeout", retryable=True)
        latency = round(1000 * (time.monotonic() - start))
        tokens = result.input_tokens if result else error.tokens
        # Cost is durable even if a later publication transaction conflicts or is discarded.
        async with self.factory.begin() as db:
            await db.execute(
                update(Attempt)
                .where(Attempt.id == c.lease, Attempt.project_id == c.project_id)
                .values(
                    latency_ms=latency,
                    input_tokens=tokens,
                    cost_nano_usd=tokens * settings.MINER_INPUT_NANO_USD if tokens else None,
                    outcome=case(
                        (Attempt.outcome == "lease_expired", Attempt.outcome),
                        else_=error.code if error else "received",
                    ),
                )
            )
        try:
            await self.limiter.complete(c, projection.estimated_tokens, tokens, error.code if error else None, bundle)
        except (RedisError, TimeoutError, OSError):
            logger.warning("miner_permit_reconciliation_deferred", project_ref=project_ref(c.project_id))
        if error:
            await self.defer(
                c,
                error.code,
                delay=max(error.retry_after, random.uniform(0.5, 1.5) * 2 ** min(t.attempts + 1, 6)),
                # A rejected template or malformed answer exhausts this
                # target only. Repeated faults trip its bundle circuit.
                permanent=not error.retryable
                and error.code not in ("safety_blocked", "provider_contract", "invalid_response"),
                skip=error.code in ("safety_blocked", "provider_contract", "invalid_response"),
                scan=scan,
            )
        elif result:
            await self.publish(c, evidence, digest, scan, result=result, intent=intent)

    async def _return_unsent(self, c: Claim, scan: Scan) -> None:
        """Undo a delayed authorization known never to have reached the provider."""
        async with self.factory.begin() as db:
            miner, t = await locked_target(db, c)
            await DecisionLedger(db).release(c.project_id, scan.id, c.lease)
            if not miner or not t:
                return
            receipt = await db.get(Attempt, c.lease)
            if receipt and receipt.project_id == c.project_id and receipt.outcome == "dispatched":
                await db.delete(receipt)
            retry = t.due_at is not None and miner.state in (State.RUNNING, State.LIMITED)
            if t.generation == c.generation:
                t.attempts = max(0, t.attempts - 1)
                if retry:
                    t.due_at = datetime.now(UTC) + timedelta(seconds=random.uniform(1, 3))
                    t.reason = "dispatch_delayed"
                elif t.current_id is None:
                    t.reason = "admission closed"
            await finish(db, miner, t, preserve_due=retry)

    async def authorize(self, c: Claim, evidence: Evidence, scan: Scan) -> bool:
        """Final dispatch fence, period check, cap reservation and physical attempt receipt."""
        async with self.factory.begin() as db:
            try:
                sub, pricing = await subscription(db, c.project_id, lock=True)
            except PeriodTransition:
                miner, t = await locked_target(db, c)
                await self._wait_for_period(db, c, miner, t)
                return False
            except AuthorizationError:
                miner, t = await locked_target(db, c)
                if miner and t:
                    await self._block(db, miner, t, "subscription_unavailable")
                return False
            miner, t = await locked_target(db, c)
            now = datetime.now(UTC)
            if not t or not miner:
                return False
            if t.expires_at <= now:
                await expire_claim(db, miner, t)
                return False
            if not current(c, t, now) or miner.state != State.RUNNING or miner.version != c.version:
                await finish(db, miner, t, preserve_due=miner.state in (State.RUNNING, State.LIMITED))
                return False
            if (
                not consent_current(miner.consent, sub.plan, pricing)
                or Policy.model_validate(miner.policy) != c.policy
            ):
                await self._block(db, miner, t, "consent_required")
                return False
            if t.backfill_id:
                job = await db.get(Backfill, (c.project_id, t.backfill_id))
                if not job or job.status not in ("active", "queued") or job.policy_version != miner.policy_version:
                    t.quality = Quality.UNAVAILABLE
                    t.reason = "history cancelled"
                    await finish(db, miner, t)
                    return False
            await dispatch_fence(db)
            period = (
                select(Record.id)
                .where(
                    Record.org_id == c.org_id,
                    Record.period_start == sub.current_period_start,
                    Record.period_end == sub.current_period_end,
                    Record.billed.is_(False),
                )
                .exists()
            )
            record, suspended = (await db.execute(select(period, blocked()))).one()
            if suspended or self.stopping:
                # Preserve the same work and any earlier valid result. A fleet
                # stop does not revoke project consent or consume retry budget.
                if t.current_id is None:
                    t.reason = "egress_disabled"
                await finish(db, miner, t, preserve_due=True)
                return False
            now = datetime.now(UTC)
            if t.expires_at <= now + timedelta(seconds=settings.MINER_TIMEOUT_SECONDS + 2):
                await finish(db, miner, t, preserve_due=True)
                return False
            if not sub.current_period_start <= now < sub.current_period_end:
                await self._wait_for_period(db, c, miner, t)
                return False
            if not record:
                await self._block(db, miner, t, "meter_unavailable")
                return False
            if not await DecisionLedger(db).reserve(
                project=c.project_id,
                sub=sub,
                kind=c.kind,
                origin=c.origin,
                scan_id=scan.id,
                lease=c.lease,
                expires=t.expires_at,
                cap=c.policy.cap,
                now=now,
            ):
                meter = await db.get(Meter, (c.project_id, sub.current_period_start))
                if meter and c.policy.cap and meter.traces + meter.sessions >= c.policy.cap:
                    miner.state = State.LIMITED
                    miner.version += 1
                    miner.reason = "project_cap"
                    miner.retry_at = sub.current_period_end
                    miner.gap_start = now
                t.due_at = now + timedelta(seconds=5)
                t.reason = "awaiting budget"
                await finish(db, miner, t, preserve_due=True)
                return False
            t.authorized_at = now
            t.attempts += 1
            db.add(
                Attempt(
                    id=c.lease,
                    project_id=c.project_id,
                    scan_id=scan.id,
                    model=evidence.projection.bundle.model,
                    bundle=evidence.projection.bundle.revision,
                    price_revision=price_revision(),
                    period_start=sub.current_period_start,
                    created_at=now,
                    retry=t.attempts > 1,
                    estimated_tokens=evidence.projection.estimated_tokens,
                )
            )
            return True

    @staticmethod
    async def _wait_for_period(
        db: AsyncSession, c: Claim, miner: MinerPolicyModel | None, t: Target | None, attempt: Attempt | None = None
    ) -> None:
        """Release an old authorization and recheck the same work under the next active terms."""
        now = datetime.now(UTC)
        if miner and t and t.expires_at <= now:
            await expire_claim(db, miner, t)
            return
        if attempt and attempt.project_id == c.project_id and attempt.outcome != "lease_expired":
            attempt.outcome = "period_closed"
            await DecisionLedger(db).release(c.project_id, attempt.scan_id, c.lease)
        if not miner or not t:
            return
        if not current(c, t, now) or miner.state != State.RUNNING:
            await finish(db, miner, t, preserve_due=miner.state in (State.RUNNING, State.LIMITED))
            return
        # An unstarted call spends no retry slot. A stale response remains
        # in operational costs and still consumes its physical attempt.
        retry = t.due_at is not None and t.attempts < settings.MINER_MAX_ATTEMPTS
        if not t.current_id:
            t.reason = "awaiting billing period" if retry else "period closed"
        if retry:
            t.due_at = now + timedelta(seconds=30)
        await finish(db, miner, t, preserve_due=retry)

    @staticmethod
    async def _block(db: AsyncSession, miner: MinerPolicyModel, t: Target, reason: str) -> None:
        """Fence new work without losing a good result during a failed optional rescan."""
        if miner.state == State.RUNNING:
            miner.state = State.ERROR
            miner.reason = reason
            miner.gap_start = datetime.now(UTC)
            miner.version += 1
        if t.current_id is None:
            t.quality = Quality.UNAVAILABLE
            t.reason = reason
            t.x, t.y = position(t.id, t.quality)
        await finish(db, miner, t)

    async def defer(
        self,
        c: Claim,
        reason: str,
        *,
        delay: float = 0,
        permanent: bool = False,
        skip: bool = False,
        stale: bool = False,
        scan: Scan | None = None,
        local: Evidence | None = None,
    ) -> None:
        """Release unused reservations on failure. Back off without misclassifying quality."""
        async with self._write_turn(c.project_id), self.factory.begin() as db:
            miner, t = await locked_target(db, c)
            now = datetime.now(UTC)
            if miner and t and t.expires_at <= now:
                await expire_claim(db, miner, t)
                return
            if scan:
                await DecisionLedger(db).release(c.project_id, scan.id, c.lease)
            if not miner or not t:
                return
            if not current(c, t, now):
                await finish(db, miner, t, preserve_due=True)
                return
            if t.current_id and t.backfill_id and (skip or permanent or t.attempts >= settings.MINER_MAX_ATTEMPTS):
                # A failed optional history run cannot invalidate the last good assessment.
                await finish(db, miner, t)
                return
            t.reason = reason[:120]
            if local and (local.diagnostics or local.projection.skipped):
                t.local_evidence = {
                    "generation": c.generation,
                    "evidence": local.manifest,
                    "diagnostics": local.diagnostics,
                    "skipped": local.projection.skipped,
                    "operations": local.path,
                }
            if permanent and miner.state == State.RUNNING:
                miner.state = State.ERROR
                miner.reason = reason
                miner.version += 1
                miner.gap_start = now
            retry = (
                not skip
                and not permanent
                and t.attempts < settings.MINER_MAX_ATTEMPTS
                and miner.state == State.RUNNING
            )
            if retry:
                t.due_at = now + timedelta(seconds=min(86400, max(0.1, delay)))
            else:
                t.quality = Quality.STALE if stale else Quality.UNAVAILABLE
                t.x, t.y = position(t.id, t.quality)
            await finish(db, miner, t, preserve_due=retry)

    async def publish(
        self,
        c: Claim,
        evidence: Evidence,
        digest: str,
        scan: Scan,
        *,
        result: DecisionResponse | None = None,
        cached: Assessment | None = None,
        intent: str | None = None,
    ) -> None:
        """One atomic conditional write for results, evidence, issues, controls and settlement."""
        projection = evidence.projection
        bundle = projection.bundle
        # Classify precisely the real[] slots the drawer and all future replays read.
        slots = cached.slots if cached else array("f", pack(bundle, result.answers)).tolist()
        answers = unpack(bundle, slots)
        tool_match = array("f", [projection.tool_match])[0] if projection.tool_match is not None else None
        verdicts = score_bundle(bundle, answers, c.policy.thresholds, tool_match=tool_match)
        if not any(v.score is not None for v in verdicts.values()):
            await self.defer(c, "all inapplicable", skip=True, scan=scan)
            return
        async with self._write_turn(c.project_id), self.factory.begin() as db:
            transition = False
            try:
                sub, pricing = await subscription(db, c.project_id, lock=True)
            except PeriodTransition:
                sub, transition = None, True
            except AuthorizationError:
                sub = None
            miner, t = await locked_target(db, c)
            now = datetime.now(UTC)
            if miner and t and t.expires_at <= now:
                await expire_claim(db, miner, t)
                return
            ledger = DecisionLedger(db)
            attempt = await db.get(Attempt, c.lease) if result else None
            if transition or (
                sub is not None
                and (
                    not sub.current_period_start <= now < sub.current_period_end
                    or (attempt and attempt.period_start != sub.current_period_start)
                )
            ):
                await self._wait_for_period(db, c, miner, t, attempt)
                return
            interruption = None
            if sub is None:
                interruption = "subscription_unavailable"
            elif miner and not consent_current(miner.consent, sub.plan, pricing):
                interruption = "consent_required"
            if interruption or not (
                miner
                and t
                and current(c, t, now)
                and miner.state in (State.RUNNING, State.DRAINING, State.LIMITED)
                and Policy.model_validate(miner.policy) == c.policy
                and (cached or (t.authorized_at and attempt and attempt.scan_id == scan.id))
            ):
                if attempt and attempt.outcome != "lease_expired":
                    attempt.outcome = "superseded"
                await ledger.release(c.project_id, scan.id, c.lease)
                if miner and t:
                    if interruption and current(c, t, now):
                        await self._block(db, miner, t, interruption)
                    else:
                        newer = t.generation != c.generation or miner.version != c.version
                        await finish(db, miner, t, preserve_due=newer and miner.state == State.RUNNING)
                return
            assessment = cached
            if result:
                await db.execute(
                    insert(Spec)
                    .values(project_id=c.project_id, revision=bundle.revision, spec=bundle.model_dump(mode="json"))
                    .on_conflict_do_nothing()
                )
                assessment = Assessment(
                    project_id=c.project_id,
                    target_id=t.id,
                    generation=c.generation,
                    spec=bundle.revision,
                    digest=digest,
                    intent=intent or t.intent,
                    scan_id=scan.id,
                    slots=slots,
                    tool_match=tool_match,
                    provider_revision=result.model_revision,
                    input_tokens=result.input_tokens,
                    policy_version=miner.policy_version,
                )
                db.add(assessment)
                await db.flush()
            attrs = dict(
                assessment_id=assessment.id,
                generation=t.generation,
                manifest=pack_manifest(evidence.manifest),
                skipped=projection.skipped,
                diagnostics=evidence.diagnostics,
                path=evidence.path,
                thresholds=c.policy.thresholds,
            )
            await db.execute(
                insert(Binding)
                .values(project_id=c.project_id, target_id=t.id, **attrs)
                .on_conflict_do_update(index_elements=["project_id", "target_id"], set_=attrs)
            )
            t.current_id = assessment.id
            t.intent = assessment.intent
            t.policy_version = miner.policy_version
            t.local_evidence = (
                {
                    "generation": c.generation,
                    "closure": evidence.closure,
                    "provisional": evidence.provisional,
                    "stratum": evidence.stratum,
                }
                if evidence.closure or evidence.provisional or evidence.stratum
                else None
            )
            t.reason = None
            first_publication = t.scan_id is None
            t.scan_id = assessment.scan_id
            if scan.prior:
                t.last_scan = scan.prior.settled_at
                t.corrections = scan.prior.corrections
            if result:
                if scan.correction:
                    t.corrections += 1
                else:
                    t.corrections = 0
                    t.last_scan = now
                if scan.reopened:
                    t.reopens += 1
            previous_at = None
            if t.kind == "session":
                t.turn_ids = [UUID(v) for v in evidence.turns]
                # A moved or backfilled turn can be the latest arrival without
                # being the last task. Classify the validated snapshot itself.
                endpoint = evidence.endpoint
                if endpoint is None:
                    raise ConflictError("Missing session endpoint.")
                previous_at = t.source_at
                t.source_at = endpoint.started_at
                t.workflow = endpoint.workflow
                t.release = endpoint.release
                t.environment = endpoint.environment
            # Flush the final placement and released lease together. An
            # intermediate node update would rewrite every spatial index.
            with db.no_autoflush:
                await group(db, t, verdicts, evidence, first_publication=first_publication)
            t.first_dirty = t.due_at = None
            clear_lease(t)
            if result:
                charged = await ledger.settle(c.project_id, sub, scan.id, c.lease, now)
                attempt.outcome = "published" if charged else "corrected"
                if c.policy.cap and miner.state == State.RUNNING:
                    meter = await db.get(Meter, (c.project_id, sub.current_period_start))
                    if meter.traces + meter.sessions >= c.policy.cap:
                        miner.state = State.LIMITED
                        miner.version += 1
                        miner.reason = "project_cap"
                        miner.retry_at = sub.current_period_end
                        miner.gap_start = now
            await finish(db, miner, t, previous_at=previous_at)

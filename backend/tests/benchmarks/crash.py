"""Kill only our own simulated Miner child at five publication boundaries.

Run this on an otherwise idle, migrated test stack. A fresh process uses its
own database connections, the real Redis limiter and a deterministic simulator.
No database clean-up hooks, exceptions or task cancellation execute in the
killed worker. Recovery advances only the test target's lease clock.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import signal
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import redis.asyncio as redis
from sqlalchemy import func, select, update

from app.core.traces.entities import Trace
from app.infrastructure.db.models import (
    DecisionAttemptModel as Attempt,
    DecisionUsageModel as Usage,
    MinerAssessmentModel as Assessment,
    MinerEvidenceModel as Evidence,
    MinerFindingModel as Finding,
    MinerTargetModel as Target,
)
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.redis.miner import RateLimiter
from app.services.miner_worker_service import MinerWorker
from tests.benchmarks.miner import engine, sessions, settings, verify_environment
from tests.benchmarks.workers import Simulator, project_setup, report, verify

POINTS = ("claimed", "provider_accepted", "receipt_committed", "settlement_uncommitted", "published")


def _simulation(secret: str):
    return patch.multiple(
        settings,
        MINER_DIGEST_KEY=secret,
        GEMINI_API_KEY="simulation-only",
    )


def _replica(point, project, secret, arrived):
    verify_environment()

    async def checkpoint(name):
        if name == point:
            arrived.send(name)
            await asyncio.Event().wait()

    class Provider(Simulator):
        async def __call__(self, state, bundle):
            await checkpoint("provider_accepted")
            return await super().__call__(state, bundle)

    class Worker(MinerWorker):
        async def publish(self, *args, **kwargs):
            await checkpoint("receipt_committed")
            await super().publish(*args, **kwargs)
            await checkpoint("published")

    original = DecisionLedger.settle

    async def before_commit(ledger, *args, **kwargs):
        result = await original(ledger, *args, **kwargs)
        # Both the assessment and the corresponding settlement have reached
        # PostgreSQL, including the meter, daily and organization updates.
        await checkpoint("settlement_uncommitted")
        return result

    async def run():
        async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
            worker = Worker(sessions, RateLimiter(client), provider=Provider(0, 0))
            (claim,) = await worker.work.claim(1)
            assert claim.project_id == project
            await checkpoint("claimed")
            sources = await worker.work.load([claim])
            await worker.process(claim, *worker.prepare(claim, *sources[claim.target_id]))
            raise RuntimeError("Worker passed the requested checkpoint.")

    with (
        _simulation(secret),
        patch.object(DecisionLedger, "settle", before_commit),
        patch("app.infrastructure.llm.engine.LLMEngine.decide", side_effect=AssertionError("Live provider forbidden")),
    ):
        asyncio.run(run())


def _interrupt(point, project, secret):
    """Never address a PID supplied by the caller. Kill only this spawned process."""
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_replica, args=(point, project, secret, writer))
    child.start()
    writer.close()
    try:
        if not reader.poll(60) or reader.recv() != point:
            raise RuntimeError("Child failed to reach the chosen boundary.")
    finally:
        reader.close()
        if child.is_alive():
            child.kill()
        child.join(20)
        assert child.exitcode == -signal.SIGKILL
        child.close()


async def _count(db, model, project: UUID, *filters) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(model.project_id == project, *filters))


async def _visible(project: UUID, published: bool, reserved: bool):
    async with sessions() as db:
        assert await _count(db, Target, project, Target.current_id.is_not(None)) == int(published)
        assert await _count(db, Assessment, project) == int(published)
        assert await _count(db, Evidence, project) == int(published)
        assert bool(await _count(db, Finding, project, Finding.active)) is published
        assert await _count(db, Usage, project, Usage.status == "settled") == int(published)
        assert await _count(db, Usage, project, Usage.status == "reserved") == int(reserved)


async def _case(point: str, client):
    project = await project_setup(f"Crash test {point}")
    secret = uuid4().hex
    start = datetime.now(UTC)
    trace = Trace(
        trace_id=uuid4(),
        project_id=project,
        name="synthetic_check_in",
        input="Book a room.",
        output="Inventory rejected. Your booking is confirmed.",
        status="COMPLETED",
        started_at=start - timedelta(seconds=1),
        ended_at=start,
    )
    async with sessions.begin() as db:
        await TraceRepository(db).upsert_trace(trace)
        await db.execute(update(Target).where(Target.project_id == project).values(due_at=start))
    await asyncio.to_thread(_interrupt, point, project, secret)
    published = point == "published"
    reserved = point not in ("claimed", "published")
    await _visible(project, published, reserved)
    async with sessions.begin() as db:
        if point in ("receipt_committed", "settlement_uncommitted"):
            assert await _count(db, Attempt, project, Attempt.input_tokens > 0, Attempt.outcome == "received") == 1
        await db.execute(
            update(Target).where(Target.project_id == project, Target.lease.is_not(None)).values(expires_at=start)
        )

    with _simulation(secret):
        provider = Simulator(0, 0)
        replacement = MinerWorker(sessions, RateLimiter(client), provider=provider)
        assert await replacement.work.recover() == int(not published)
        await _visible(project, published, False)
        assert await replacement.run_once(1) == int(not published)
        await _visible(project, True, False)
        # Repeat a committed trace after a lost acknowledgement. The worker
        # must bind the matching receipt without sending or charging again.
        async with sessions.begin() as db:
            await TraceRepository(db).upsert_trace(trace)
            await db.execute(update(Target).where(Target.project_id == project).values(due_at=start))
        assert await replacement.run_once(1) == 1
        assert provider.calls == int(not published)
        assert await replacement.run_once(1) == 0
        await _visible(project, True, False)
        await verify([project], 1)
        async with sessions() as db:
            assert await _count(db, Attempt, project) == 1 + int(reserved)
            assert await _count(db, Attempt, project, Attempt.outcome == "lease_expired") == int(reserved)
        report(boundary=point, settled=1, attempts=1 + int(reserved), reserved=0, redelivery_calls=0)


async def main():
    """Exercise all boundaries against isolated test services without flushing Redis."""
    verify_environment()
    if not __debug__:
        raise RuntimeError("Validation requires Python assertions.")
    try:
        with patch(
            "app.infrastructure.llm.engine.LLMEngine.decide", side_effect=AssertionError("Live provider forbidden")
        ):
            async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
                for point in POINTS:
                    await _case(point, client)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

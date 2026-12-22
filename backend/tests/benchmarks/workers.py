"""Synthetic mixed Miner soak against the disposable test database only.

Exercise real trace writes, quotas, leases, redaction, publication, clustering,
history-free live usage and recovery. There is no HTTP provider or Stripe client.
Use an integer number of 10-turn sessions per organization in each phase.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import redis.asyncio as redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.evals.decisions.schema import Answer, DecisionResponse, Noul, Score
from app.core.miner.policy import Policy
from app.core.traces.entities import Span, Trace
from app.infrastructure.db.models import (
    DecisionAttemptModel as Attempt,
    MinerTargetModel as T,
    OrganizationModel,
    ProjectModel,
)
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.miner_maintenance_repo import repair_rollups
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.llm.decisions import DecisionError
from app.infrastructure.redis.miner import RateLimiter
from app.registry.constants import SubscriptionPlan
from app.services.miner_service import MinerService
from app.services.miner_worker_service import MinerWorker
from tests.benchmarks.miner import engine, sessions, settings, summary, verify_environment
from tests.miner_approval import approved


def report(**kwargs):
    """Print aggregate timing or load information, never request text."""
    print(json.dumps(kwargs), flush=True)


class Simulator:
    """Local, deterministic typed provider with configurable slowdown and retryable faults."""

    def __init__(self, delay, fault, *, tail_every=0):
        self.tail_every = tail_every
        self.delay = delay
        self.fault = fault
        self.slow = False
        self.calls = 0
        self.active = 0
        self.peak = 0

    def failures(self, state, bundle) -> set[str]:
        """Match the fixed booking rejection in the load profile."""
        return {r.metric_name for r in bundle.recipes} if "rejected" in state.lower() else set()

    async def __call__(self, state, bundle):
        """Simulate provider latency without calling the model."""
        self.calls += 1
        call = self.calls
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            slow = self.slow or (self.tail_every and call % self.tail_every == 0)
            await asyncio.sleep(self.delay * (5 if slow else 1))
        finally:
            self.active -= 1
        if self.fault and call % self.fault == 0:
            raise DecisionError("provider_unavailable", retryable=True)
        failures = self.failures(state, bundle)
        answers = {}
        for k, q in bundle.questions.items():
            low = k.rsplit("_q", 1)[0] in failures
            if isinstance(q, Noul):
                answers[k] = Answer(probabilities=(0.04 if low else 0.96,), confidence=0.96)
            elif isinstance(q, Score):
                level = 0 if low else len(q.levels) - 1
                answers[k] = Answer(
                    probabilities=tuple(float(i == level) for i in range(len(q.levels))),
                    reported_score=level,
                    confidence=1,
                )
            else:
                raise AssertionError("Review fixture before simulating new question types")
        tokens = 6000 if bundle.recipes[0].scope == "session" else 3000
        return DecisionResponse(
            answers=answers,
            model=bundle.model,
            input_tokens=tokens,
            cost_nano_usd=100 * tokens,
            price_revision="simulation",
        )


async def project_setup(label, quiet_seconds=1):
    """Provision a synthetic paid-plan project and the ordinary local consent record."""
    org, project = uuid4(), uuid4()
    async with sessions.begin() as db:
        db.add(OrganizationModel(id=org, name="Synthetic load only"))
        await db.flush()
        db.add(ProjectModel(id=project, org_id=org, name=label))
        await db.flush()
        billing = BillingRepository(db)
        sub = await billing.create_subscription(
            org, SubscriptionPlan.STARTUP, stripe_subscription_id="synthetic_" + str(org)
        )
        await billing.create_usage_record(org, sub.current_period_start, sub.current_period_end)
        svc = MinerService(db, project)
        await svc.mutate(
            "start",
            await approved(
                svc,
                Policy(
                    uncapped=True,
                    trace_quiet_seconds=quiet_seconds,
                    session_quiet_seconds=60,
                    trust_session_close=True,
                ),
            ),
            "synthetic-start",
            uuid4(),
        )
    return project


async def record(project, i, repository=TraceRepository, queue=None, row=0):
    start = datetime.now(UTC)
    trace = uuid4()
    failure = i % 17 == 0
    booking = Trace(
        trace_id=trace,
        project_id=project,
        session_id=f"visit-{i // 10}",
        started_at=start - timedelta(seconds=0.2),
        ended_at=start,
        name="reserve",
        release="canary" if i % 3 == 0 else "stable",
        status="COMPLETED",
        environment="production",
        input=f"Please reserve a room for day {i}.",
        output="Booking confirmed.",
        metadata={"miner.session_closed": i % 10 == 9, "miner.terminal": True},
        spans=[
            Span(
                span_id=uuid4(),
                trace_id=trace,
                kind="TOOL",
                name="reserve_hotel",
                input={"day": i},
                output={"code": "inventory_rejected"} if failure else {"success": True},
                started_at=start - timedelta(seconds=0.1),
                ended_at=start,
                status="ERROR" if failure else "OK",
            )
        ],
    )
    if queue:
        from app.infrastructure.queue.tasks import process_trace

        if settings.CELERY_TASK_ALWAYS_EAGER or settings.REDIS_DB != 14 or not queue.startswith("miner-fleet-"):
            raise ValueError("Use the isolated prefork test queue")
        tick = time.monotonic_ns()
        process_trace.apply_async(
            args=(booking.model_dump(mode="json"),),
            queue=queue,
            headers={"bench_sent": tick, "bench_row": row},
        )
        return (time.monotonic_ns() - tick) / 1e6
    tick = time.perf_counter()
    async with sessions.begin() as db:
        await repository(db).upsert_trace(booking)
    return (time.perf_counter() - tick) * 1000


def producer(projects, sequence, turns, rate, baseline=None, queue=None):
    """Run in an isolated ingestion process with its own pool, as in Compose."""
    verify_environment()
    repository = TraceRepository
    if baseline and not queue:
        from tests.benchmarks.ingestion import previous_repository

        repository = previous_repository(baseline)

    async def write():
        try:
            # Stagger clients evenly. Each project retains ordered turn commits.
            started = time.perf_counter()

            async def lane(index, project):
                values = []
                for i in range(turns):
                    when = started + (i * len(projects) + index) / rate
                    await asyncio.sleep(max(0, when - time.perf_counter()))
                    values.append(
                        await record(project, sequence + i, repository, queue, (sequence + i) * len(projects) + index)
                    )
                return values

            return [t for times in await asyncio.gather(*(lane(i, p) for i, p in enumerate(projects))) for t in times]
        finally:
            await engine.dispose()

    return asyncio.run(write())


async def stats(projects):
    async with sessions() as db:
        row = await db.execute(
            select(
                func.count(),
                func.count(T.current_id),
                func.count(T.due_at),
                func.count(T.lease),
                func.count().filter(T.quality == "flagged"),
            ).where(T.project_id.in_(projects))
        )
        return dict(zip(("n", "published", "queued", "leased", "flagged"), row.one(), strict=True))


async def verify(projects, expected):
    """Compare eligible targets, unsettled reservations, organization totals and distinct publications."""
    async with sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""
            SELECT p.project_id, p.state,
               (SELECT count(*) FROM miner_targets t WHERE t.project_id=p.project_id AND t.current_id IS NOT NULL) AS current,
               (SELECT count(distinct scan_id) FROM miner_assessments a WHERE a.project_id=p.project_id) AS unique_scans,
               (SELECT count(*) FROM decision_eval_usage u WHERE u.project_id=p.project_id AND u.status='settled') AS settled,
               (SELECT count(*) FROM decision_eval_usage u WHERE u.project_id=p.project_id AND u.status='reserved') AS reserved,
               (SELECT sum(decision_trace_eval_count+decision_session_eval_count) FROM usage_records r WHERE r.org_id=j.org_id) AS billed,
               (SELECT sum(d.traces+d.sessions) FROM decision_usage_days d WHERE d.project_id=p.project_id) AS days,
               (SELECT sum(m.traces+m.sessions) FROM miner_meters m WHERE m.project_id=p.project_id) AS meter,
               (SELECT sum(m.reserved) FROM miner_meters m WHERE m.project_id=p.project_id) AS outstanding
            FROM miner_policy p JOIN projects j ON j.id=p.project_id
            WHERE p.project_id=any(CAST(:projects AS uuid[]))
        """),
                    dict(projects=projects),
                )
            )
            .mappings()
            .all()
        )
        # Aggregate inside PostgreSQL. A full-day exercise would otherwise
        # materialize millions of tuples and several complete latency arrays.
        elapsed = func.extract("epoch", T.last_scan - T.changed_at)
        latencies = (
            await db.execute(
                select(
                    T.kind,
                    func.count(),
                    func.percentile_disc(0.5).within_group(elapsed),
                    func.percentile_disc(0.95).within_group(elapsed),
                    func.max(elapsed),
                )
                .where(T.project_id.in_(projects), T.last_scan.is_not(None), T.last_scan >= T.changed_at)
                .group_by(T.kind)
            )
        ).all()
        outcomes = dict(
            (
                await db.execute(
                    select(Attempt.outcome, func.count())
                    .where(Attempt.project_id.in_(projects))
                    .group_by(Attempt.outcome)
                )
            ).all()
        )
        report(
            visibility_seconds={
                kind: dict(n=n, p50=round(float(p50), 2), p95=round(float(p95), 2), max=round(float(high), 2))
                for kind, n, p50, p95, high in latencies
            },
            outcomes=outcomes,
        )
        for r in rows:
            assert (
                r["current"] == r["unique_scans"] == r["settled"] == r["billed"] == r["meter"] == r["days"] == expected
                and r["reserved"] == r["outstanding"] == 0
            ), dict(r)
        assert len(rows) == len(projects)


async def run(args):
    verify_environment()
    # This process only, with a fake key, a mandatory simulator, and the
    # underlying SDK patched to fail if called. No deployment config changes.
    settings.GEMINI_API_KEY = "test-only"
    settings.MINER_DIGEST_KEY = uuid4().hex
    settings.MINER_WORKER_CONCURRENCY = args.concurrency
    projects = [await project_setup(f"Miner soak {i}") for i in range(args.orgs)]
    provider = Simulator(args.delay_ms / 1000, args.fault_every)
    worker_engine = create_async_engine(settings.DATABASE_URL, pool_size=args.pool, max_overflow=0, pool_pre_ping=True)
    factory = async_sessionmaker(worker_engine, expire_on_commit=False)
    stop = asyncio.Event()
    start = time.perf_counter()

    async def consume(worker):
        while not stop.is_set():
            n = await worker.run_once()
            if not n:
                await asyncio.sleep(0.1)

    async def maintain(worker):
        while not stop.is_set():
            await worker.work.recover(32)
            await repair_rollups(factory, 8)
            try:
                await asyncio.wait_for(stop.wait(), 5)
            except TimeoutError:
                pass

    loop = asyncio.get_running_loop()
    upstream = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    if args.baseline:
        from tests.benchmarks.ingestion import plain_project

        reference = [await plain_project() for _ in projects]
        for name, multiplier in [("steady", 1), ("burst", 2)]:
            times = await loop.run_in_executor(
                upstream, producer, reference, 0, args.turns * multiplier, args.rate * multiplier, args.baseline
            )
            report(phase="baseline_" + name, ingestion_ms=summary(times))
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
        workers = [MinerWorker(factory, RateLimiter(client), provider=provider) for _ in range(args.workers)]
        jobs = [asyncio.create_task(consume(worker)) for worker in workers] + [
            asyncio.create_task(maintain(workers[0]))
        ]
        try:
            report(projects=list(map(str, projects)), params=vars(args))
            await loop.run_in_executor(upstream, producer, projects, 0, 1, args.rate)
            start = time.perf_counter()
            sequence = 1
            for name, multiplier in [("steady", 1), ("burst", 2), ("slow", 1), ("recovery", 1)]:
                provider.slow = name == "slow"
                n = args.turns * multiplier
                recent = await loop.run_in_executor(upstream, producer, projects, sequence, n, args.rate * multiplier)
                if any(t.done() for t in jobs):
                    await asyncio.gather(*(t for t in jobs if t.done()))
                sequence += n
                report(
                    phase=name,
                    elapsed=round(time.perf_counter() - start, 2),
                    ingestion_ms=summary(recent),
                    **await stats(projects),
                )
            # Fill the final open conversation so the last turn is closed.
            while sequence % 10:
                await asyncio.gather(*(record(p, sequence) for p in projects))
                sequence += 1
            expected = sequence + sequence // 10
            deadline = time.perf_counter() + args.drain
            while time.perf_counter() < deadline:
                latest = await stats(projects)
                if latest["published"] == expected * len(projects) or not latest["queued"]:
                    break
                if any(t.done() for t in jobs):
                    await asyncio.gather(*(t for t in jobs if t.done()))
                await asyncio.sleep(0.5)
            elapsed = time.perf_counter() - start
            report(
                phase="drained",
                elapsed=round(elapsed, 2),
                attempts=provider.calls,
                peak=provider.peak,
                scans_per_second=round(latest["published"] / elapsed, 2),
                **latest,
            )
            await verify(projects, expected)
        finally:
            stop.set()
            await asyncio.gather(*jobs)
            await worker_engine.dispose()
            upstream.shutdown()


async def main():
    """Run a paced workload with explicit wall-clock parameters."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", help="Optional trusted previous checkout to measure before the mixed run.")
    parser.add_argument("--orgs", type=int, default=5)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--turns", type=int, default=20, help="Turns per organization per steady phase.")
    parser.add_argument("--rate", type=float, default=15, help="Steady total trace writes/second, excluding sessions.")
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--pool", type=int, default=10)
    parser.add_argument("--delay-ms", type=int, default=80)
    parser.add_argument("--fault-every", type=int, default=43)
    parser.add_argument("--drain", type=int, default=120)
    args = parser.parse_args()
    if not (
        1 <= args.orgs <= 100
        and 1 <= args.workers <= 16
        and 1 <= args.concurrency <= 128
        and 1 <= args.pool <= 50
        and 1 <= args.turns <= 100000
        and 0 < args.rate <= 200
        and args.drain > 0
        and min(args.fault_every, args.delay_ms) >= 0
    ):
        parser.error("Use bounded nonnegative test parameters")
    try:
        with patch(
            "app.infrastructure.llm.engine.LLMEngine.decide", side_effect=AssertionError("Remote calls forbidden")
        ):
            await run(args)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

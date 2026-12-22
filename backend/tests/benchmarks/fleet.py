"""Sustained simulation with independent worker processes and production-sized quiet windows.

A separate paced ingestion process shares only the isolated test database and
Redis with the replicas. No credentials, external clients or billing calls.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import multiprocessing
import resource
import sys
import time
from array import array
from concurrent.futures import ProcessPoolExecutor
from unittest.mock import patch
from uuid import uuid4

import redis.asyncio as redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infrastructure.db.repositories.miner_maintenance_repo import reconcile_meters, repair_rollups
from app.infrastructure.db.repositories.miner_work_repo import MinerWorkRepository
from app.infrastructure.redis.miner import RateLimiter
from app.services.miner_worker_service import MinerWorker
from tests.benchmarks.ingestion import plain_project
from tests.benchmarks.ingress import Ingress, trace_pool
from tests.benchmarks.miner import engine, sessions, settings, summary, verify_environment
from tests.benchmarks.storage import counters, sizes
from tests.benchmarks.workers import Simulator, producer, project_setup, report, stats, verify


def peak_memory_mib() -> float:
    """Peak resident memory of this test process, including its client dependencies."""
    amount = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(amount / (1024**2 if sys.platform == "darwin" else 1024), 1)


def replica(args, secret, start, stop, slow, ready, totals, memory, index):
    """Isolate each event loop, process, database pool and HTTP simulator."""
    verify_environment()
    settings.MINER_DIGEST_KEY = secret
    settings.GEMINI_API_KEY = "test-only"
    settings.MINER_PROVIDER_TPM = args.tpm
    settings.MINER_WORKER_CONCURRENCY = args.slots

    async def consume():
        db = create_async_engine(settings.DATABASE_URL, pool_size=args.pool, max_overflow=0, pool_pre_ping=True)
        factory = async_sessionmaker(db, expire_on_commit=False)
        provider = Simulator(args.delay_ms / 1000, args.fault_every, tail_every=args.tail_every)
        try:
            async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
                await client.ping()
                async with factory() as session:
                    await session.execute(text("SELECT 1"))
                worker = MinerWorker(factory, RateLimiter(client), provider=provider)
                sample_at = 0
                ready.set()
                if not await asyncio.to_thread(start.wait, 90):
                    raise RuntimeError("Producer failed to start")
                async with asyncio.TaskGroup() as running:
                    while not stop.is_set():
                        if time.perf_counter() >= sample_at:
                            totals[index] = provider.calls
                            memory[index] = peak_memory_mib()
                            sample_at = time.perf_counter() + 10
                        provider.slow = slow.is_set()
                        if not await worker.fill_slots(running):
                            await asyncio.sleep(worker.idle_delay)
                    worker.stopping = True
        finally:
            totals[index] = provider.calls
            memory[index] = peak_memory_mib()
            await db.dispose()

    with patch(
        "app.infrastructure.llm.engine.LLMEngine.decide", side_effect=AssertionError("Unexpected provider call")
    ):
        asyncio.run(consume())


async def progress(projects):
    """Read bounded queue indexes and counters during the run. Verify against all rows after drain."""
    async with sessions() as db:
        row = await db.execute(
            text("""
            SELECT count(due_at) AS queued,
                   greatest(0, extract(epoch FROM now()-min(due_at)))::int AS overdue_seconds,
                   (SELECT count(*) FROM miner_targets WHERE project_id=ANY(CAST(:projects AS uuid[]))
                       AND lease IS NOT NULL) AS leased,
                   (SELECT coalesce(sum(traces+sessions),0) FROM miner_meters
                       WHERE project_id=ANY(CAST(:projects AS uuid[]))) AS published
            FROM miner_targets
            WHERE project_id=ANY(CAST(:projects AS uuid[]))
              AND (due_at IS NOT NULL OR quality IN ('unavailable','stale'))
        """),
            dict(projects=projects),
        )
        return dict(row.mappings().one())


async def verify_publications(projects, expected):
    """Join the drained bindings and charges. Matching grand totals alone can hide stale evidence."""
    async with sessions() as db:
        result = await db.execute(
            text("""
            SELECT date_trunc('hour', t.changed_at AT TIME ZONE 'UTC') AS hour, t.kind, count(*) AS n,
                   count(*) FILTER (WHERE b.assessment_id IS DISTINCT FROM t.current_id
                     OR b.generation IS DISTINCT FROM t.generation
                     OR a.id IS NULL OR a.generation > t.generation
                     OR u.org_id IS DISTINCT FROM p.org_id OR u.kind IS DISTINCT FROM t.kind
                     OR u.status IS DISTINCT FROM 'settled' OR u.source IS DISTINCT FROM 'miner'
                     OR t.quality NOT IN ('passed','uncertain','flagged') OR t.last_scan IS NULL) AS invalid,
                   percentile_disc(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM t.last_scan - t.changed_at)) AS p95
            FROM miner_targets t JOIN projects p ON p.id=t.project_id
            LEFT JOIN miner_evidence b ON b.project_id=t.project_id AND b.target_id=t.id
            LEFT JOIN miner_assessments a ON a.id=t.current_id AND a.target_id=t.id AND a.project_id=t.project_id
            LEFT JOIN decision_eval_usage u ON u.project_id=t.project_id AND u.scan_id=a.scan_id
            WHERE t.project_id=any(CAST(:projects AS uuid[]))
            GROUP BY 1, 2 ORDER BY 1, 2
        """),
            dict(projects=projects),
        )
        rows = [
            dict(
                hour=hour.isoformat(),
                kind=kind,
                n=n,
                invalid=invalid,
                p95=round(float(p95), 2) if p95 is not None else None,
            )
            for hour, kind, n, invalid, p95 in result
        ]
        report(hourly_visibility_seconds=rows)
        assert sum(row["n"] for row in rows) == expected
        assert not any(row["invalid"] for row in rows)


async def rate_peaks(projects):
    """Peak 60 whole seconds of authorization receipts, fleet-wide and by organization.

    Every project here has its own organization. Reserve estimates on unknown
    usage and report that count separately from measured input.
    """
    async with sessions() as db:
        row = await db.execute(
            text("""
            WITH buckets AS (
                SELECT project_id, date_trunc('second',created_at) AS bucket, count(*) AS requests,
                       sum(coalesce(input_tokens, estimated_tokens)) AS tokens, count(*)-count(input_tokens) AS unknown
                FROM decision_eval_attempts
                WHERE project_id=ANY(CAST(:projects AS uuid[]))
                GROUP BY GROUPING SETS ((1,2),(2))
            ), samples AS (
                SELECT project_id, sum(requests) OVER w AS rpm, sum(tokens) OVER w AS tpm, unknown
                FROM buckets WINDOW w AS (PARTITION BY project_id ORDER BY bucket
                    RANGE BETWEEN interval '59 seconds' PRECEDING AND CURRENT ROW)
            )
            SELECT (project_id IS NULL) AS fleet, max(rpm)::int AS peak_rpm, max(tpm)::bigint AS peak_tpm,
                   sum(unknown)::bigint AS unknown_attempts
            FROM samples GROUP BY 1 ORDER BY 1
        """),
            dict(projects=projects),
        )
        return {
            "fleet" if lane else "organization": dict(rpm=rpm, tpm=tpm, unknown_attempts=missing)
            for lane, rpm, tpm, missing in row
        }


async def measure(upstream, pool: Ingress | None, projects, start, turns, rate, baseline=None):
    """Wait for all commits before rolling the phase window or draining miners."""
    loop = asyncio.get_running_loop()
    submitted = await loop.run_in_executor(
        upstream, producer, projects, start, turns, rate, baseline, pool.queue if pool else None
    )
    if not pool:
        return submitted, {}
    total, queued, running = await pool.completed(start * len(projects), len(submitted))
    return total, {"submit_ms": submitted, "queue_ms": queued, "task_ms": running}


class Timings:
    """Keep compact timings for exact phase percentiles without retaining any messages."""

    def __init__(self):
        self.samples: dict[str, array] = {}

    def add(self, elapsed, breakdown):
        """Combine a finished window with the phase's previous writes."""
        for name, values in {"ingestion_ms": elapsed, **breakdown}.items():
            self.samples.setdefault(name, array("d")).extend(values)

    def report(self):
        """Report wall-clock latencies for each available part of the write."""
        return {name: summary(samples) for name, samples in self.samples.items()}


async def controls(args, upstream, pool):
    """Measure identical paced writes without active Miner traffic in the same producer."""
    if not args.baseline:
        return {}
    reference = [await plain_project() for _ in range(args.orgs)]
    baseline = {}
    seq = 0
    for multiplier in (1, 2):
        if multiplier == 2 and not args.stress:
            break
        rate = args.rate * multiplier
        remaining = math.ceil(args.baseline_seconds * rate / args.orgs)
        samples = Timings()
        while remaining:
            chunk = min(remaining, math.ceil(30 * rate / args.orgs))
            samples.add(*await measure(upstream, pool, reference, seq, chunk, rate, args.baseline))
            remaining -= chunk
            seq += chunk
        totals = samples.report()
        baseline[rate] = totals["ingestion_ms"]
        report(control_rate=rate, **totals)
    return baseline


async def run(args):
    """Measure an admitted rate, a 2x burst and a temporary 5x latency increase."""
    verify_environment()
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as upstream:
        async with trace_pool(args.prefork if args.baseline else 0, args.baseline) as pool:
            baseline = await controls(args, upstream, pool)
        async with trace_pool(args.prefork) as pool:
            await run_fleet(args, upstream, baseline, pool)


async def run_fleet(args, upstream, baseline, pool):
    projects = [await project_setup(f"Replica test {n}", args.quiet) for n in range(args.orgs)]
    ctx = multiprocessing.get_context("spawn")
    ready = [ctx.Event() for _ in range(args.replicas)]
    start, stop, slow = ctx.Event(), ctx.Event(), ctx.Event()
    totals = ctx.Array("i", args.replicas)
    memory = ctx.Array("d", args.replicas)
    secret = uuid4().hex
    children = [
        ctx.Process(target=replica, args=(args, secret, start, stop, slow, flag, totals, memory, i))
        for i, flag in enumerate(ready)
    ]
    for job in children:
        job.start()
    expected = 0
    t0 = time.perf_counter()
    work = MinerWorkRepository(sessions)
    halted = asyncio.Event()

    async def upkeep():
        tick = 0
        while not halted.is_set():
            await work.recover(32)
            await repair_rollups(sessions, 8)
            tick += 1
            if tick % 30 == 0:
                async with sessions.begin() as db:
                    repaired = await reconcile_meters(db)
                    if repaired:
                        raise AssertionError(f"Unexpected meter drift on {repaired} projects")
            try:
                await asyncio.wait_for(halted.wait(), 10)
            except TimeoutError:
                pass

    maintenance = asyncio.create_task(upkeep())

    def healthy():
        if maintenance.done():
            maintenance.result()
        if any(p.exitcode is not None for p in children):
            raise RuntimeError("Replica stopped unexpectedly")

    try:
        deadline = t0 + 90
        while not all(e.is_set() for e in ready):
            healthy()
            if time.perf_counter() > deadline:
                raise TimeoutError("Replica startup timeout")
            await asyncio.sleep(0.2)
        before = await counters()
        report(params=vars(args), projects=list(map(str, projects)), database=before)
        start.set()
        seq = 0
        t0 = time.perf_counter()
        last = 0
        for label, duration, multiplier in (
            ("sustain", args.seconds, 1),
            ("burst", args.stress, 2),
            ("slow", args.stress, 1),
            ("recovery", args.stress, 1),
        ):
            if label == "slow":
                slow.set()
            else:
                slow.clear()
            rate = args.rate * multiplier
            remaining = math.ceil(duration * rate / args.orgs)
            started = time.perf_counter()
            samples = Timings()
            while remaining:
                chunk = min(remaining, math.ceil(30 * rate / args.orgs))
                times, breakdown = await measure(upstream, pool, projects, seq, chunk, rate)
                healthy()
                samples.add(times, breakdown)
                seq += chunk
                remaining -= chunk
                counts = await progress(projects)
                database = await counters()
                report(
                    phase=label,
                    seconds=round(time.perf_counter() - t0, 2),
                    ingestion_ms=summary(times),
                    **{name: summary(values) for name, values in breakdown.items()},
                    database=database,
                    replica_calls=list(totals),
                    replica_peak_mib=list(memory),
                    since_last=counts["published"] - last,
                    **counts,
                )
                last = counts["published"]
                if database["database_bytes"] > args.max_database_gib * 1024**3:
                    raise AssertionError("Safety stop: synthetic data exceeded local disk budget")
                if counts["queued"] > args.max_queue:
                    raise AssertionError("Safety stop: excessive local test backlog")
            if duration:
                elapsed = time.perf_counter() - started
                results = samples.report()
                measured = results["ingestion_ms"]
                report(
                    phase_summary=label,
                    offered_traces_per_second=round(measured["n"] / elapsed, 2),
                    **results,
                    p95_change_percent=(
                        round(100 * (measured["p95"] / baseline[rate]["p95"] - 1), 2) if baseline else None
                    ),
                )
        if seq % 10:
            end = 10 - seq % 10
            await measure(upstream, pool, projects, seq, end, args.rate)
            seq += end
        expected = seq + seq // 10
        deadline = time.perf_counter() + args.drain
        while time.perf_counter() < deadline:
            healthy()
            counts = await progress(projects)
            if not counts["queued"] and not counts["leased"]:
                break
            await asyncio.sleep(2)
        counts = await stats(projects)
        elapsed = time.perf_counter() - t0
        report(
            phase="drained",
            seconds=round(elapsed, 2),
            scans_per_second=round(counts["published"] / elapsed, 2),
            **counts,
        )
        await verify(projects, expected)
        await verify_publications(projects, expected * len(projects))
        report(authorization_peaks=await rate_peaks(projects))
        assert not counts["queued"] and not counts["leased"]
        after = await counters()
        delta = {k: after[k] - before[k] for k in ("wal_bytes", "deadlocks", "temp_bytes", "blks_read", "blks_hit")}
        report(database_delta=delta, storage=await sizes())
        assert delta["deadlocks"] == 0
    finally:
        stop.set()
        start.set()
        halted.set()
        await asyncio.gather(*(asyncio.to_thread(job.join, 30) for job in children))
        for job in children:
            if job.is_alive():
                job.terminate()
                job.join()
        await maintenance
        report(calls_per_replica=list(totals), peak_mib=list(memory), exit_codes=[job.exitcode for job in children])
        if any(job.exitcode for job in children):
            raise RuntimeError("Nonzero replica exit")


async def main():
    """Use a hard test-only queue bound to avoid unattended resource exhaustion."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", help="Trusted local checkout to measure before starting the worker fleet.")
    for key, default in (
        ("baseline-seconds", 60),
        ("prefork", 0),
        ("seconds", 300),
        ("stress", 20),
        ("rate", 40),
        ("tpm", 9600000),
        ("orgs", 14),
        ("replicas", 5),
        ("slots", 16),
        ("pool", 4),
        ("quiet", 60),
        ("delay-ms", 600),
        ("fault-every", 71),
        ("tail-every", 0),
        ("drain", 300),
        ("max-queue", 30000),
        ("max-database-gib", 48),
    ):
        parser.add_argument("--" + key, type=int, default=default)
    args = parser.parse_args()
    if not (
        1 <= args.baseline_seconds <= 3600
        and 0 <= args.prefork <= 12
        and 1 <= args.seconds <= 86400
        and 0 <= args.stress <= 600
        and 1 <= args.rate <= 100
        and 0 < args.tpm <= 30_000_000
        and 1 <= args.orgs <= 100
        and 1 <= args.replicas <= 10
        and 1 <= args.slots <= 128
        and 1 <= args.pool <= 12
        and args.replicas * args.pool <= 60
        and 1 <= args.quiet <= 300
        and 0 <= args.delay_ms <= 5000
        and args.fault_every >= 0
        and args.tail_every >= 0
        and 0 < args.drain <= 3600
        and 0 < args.max_queue <= 100000
        and 0 < args.max_database_gib <= 512
    ):
        parser.error("Check the documented local load bounds.")
    try:
        await run(args)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

"""Compare committed trace writes on inactive and active projects with an optional prior checkout."""

import argparse
import asyncio
import importlib.util
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.traces.entities import Span, Trace
from app.infrastructure.db.models import MinerTargetModel, OrganizationModel, ProjectModel
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from tests.benchmarks.miner import engine, new_project, sessions, settings, summary, verify_environment


async def plain_project():
    """No policy or miner data."""
    org = uuid4()
    project = uuid4()
    async with sessions.begin() as db:
        db.add(OrganizationModel(id=org, name="Synthetic ingestion only"))
        await db.flush()
        db.add(ProjectModel(id=project, org_id=org, name="ingestion"))
    return project


def previous_repository(checkout):
    """Import the previous trace writer in isolation, preserving the test connection."""
    spec = importlib.util.spec_from_file_location(
        "reference", Path(checkout) / "backend/app/infrastructure/db/repositories/trace_repo.py"
    )
    if not spec or not spec.loader:
        raise ValueError("Invalid baseline")
    previous = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(previous)
    return previous.TraceRepository


async def run(args):
    """Perform a balanced, interleaved series of transaction time measurements."""
    verify_environment()
    references = {
        "inactive": (TraceRepository, await plain_project()),
        "active": (TraceRepository, await new_project("ingestion")),
    }
    if args.baseline:
        references = {"baseline": (previous_repository(args.baseline), await plain_project()), **references}
    # Non-prefork fallbacks open fresh connections. The pooled mode exposes
    # lock contention without masking it behind handshake latency.
    worker_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool) if args.celery_connections else None
    factory = async_sessionmaker(worker_engine, expire_on_commit=False) if worker_engine else sessions

    async def write(repo, project, n, span_count):
        trace_id = uuid4()
        now = datetime.now(UTC)
        trace = Trace(
            trace_id=trace_id,
            project_id=project,
            status="COMPLETED",
            name="booking",
            input={"request": "Room for four tomorrow"},
            output="Done",
            metadata={"language": "en", "segment": "retail"},
            started_at=now - timedelta(seconds=1),
            ended_at=now,
            environment="prod",
            release="v1",
            tags=["synthetic"],
            session_id=(
                f"private-{n}"
                if args.sessions == "distinct"
                else f"history-{n // 4}"
                if args.sessions == "shared" and n % 8 < 4
                else None
            ),
            spans=[
                Span(
                    span_id=uuid4(),
                    trace_id=trace_id,
                    name="step-" + str(i),
                    kind="LLM" if i % 2 else "TOOL",
                    input={"prompt": "Hello " * 50},
                    output={"content": "OK " * 50},
                    started_at=now,
                    ended_at=now,
                )
                for i in range(span_count)
            ],
        )
        before = time.perf_counter()
        async with factory.begin() as db:
            await repo(db).upsert_trace(trace)
        return (time.perf_counter() - before) * 1000

    sequence = 0
    for nspans in args.spans:
        measured = {k: [] for k in references}
        order = list(references)
        for i in range(args.batches + 5):
            for label in order:
                repo, project = references[label]
                times = await asyncio.gather(
                    *(write(repo, project, sequence + j, nspans) for j in range(args.writers))
                )
                if i >= 5:
                    measured[label].extend(times)
            sequence += args.writers
            order = order[1:] + order[:1]
        print(
            json.dumps(
                dict(
                    spans=nspans,
                    writers=args.writers,
                    celery_connections=args.celery_connections,
                    sessions=args.sessions,
                    times_ms={k: summary(v) for k, v in measured.items()},
                )
            ),
            flush=True,
        )
    if worker_engine:
        await worker_engine.dispose()
    async with sessions() as db:
        for label, (_, project) in references.items():
            n = await db.scalar(
                select(func.count())
                .select_from(MinerTargetModel)
                .where(MinerTargetModel.project_id == project, MinerTargetModel.kind == "trace")
            )
            assert n == (sequence if label == "active" else 0), (n, sequence, label)
            session_count, generations = (
                await db.execute(
                    select(func.count(), func.sum(MinerTargetModel.generation)).where(
                        MinerTargetModel.project_id == project, MinerTargetModel.kind == "session"
                    )
                )
            ).one()
            per_session = {}
            if label == "active" and args.sessions != "none":
                for number in range(sequence):
                    if args.sessions == "distinct":
                        per_session[number] = 1
                    elif number % 8 < 4:
                        per_session[number // 4] = 1 + per_session.get(number // 4, 0)
            assert session_count == len(per_session) and (generations or 0) == sum(per_session.values())


async def main():
    """Run with explicit test environment variables and no egress."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, help="Path to a trusted local PandaProbe checkout, e.g. 0c33f8b.")
    parser.add_argument("--batches", type=int, default=80)
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--spans", nargs="+", type=int, default=[0, 1, 5, 12])
    parser.add_argument("--sessions", choices=("shared", "distinct", "none"), default="shared")
    parser.add_argument("--celery-connections", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.writers <= 24 or not 1 <= args.batches <= 20000 or any(not 0 <= v <= 128 for v in args.spans):
        parser.error("Invalid benchmark size")
    try:
        await run(args)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

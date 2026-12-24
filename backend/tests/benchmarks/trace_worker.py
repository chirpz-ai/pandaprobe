"""Exercise the real Celery trace writer with synthetic messages on a private test queue."""

import argparse
import asyncio
import json
import re
import time
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select

from app.core.traces.entities import Span, Trace
from app.infrastructure.db.models import MinerTargetModel as Target, SpanModel, TraceModel
from app.infrastructure.queue.tasks import process_trace
from tests.benchmarks.miner import engine, new_project, sessions, settings, verify_environment


def send(project, batch, span_count, queue):
    """Use a conversation for alternate blocks of four concurrent traces."""
    trace = Trace(
        trace_id=uuid4(),
        project_id=project,
        status="COMPLETED",
        name="synthetic book",
        started_at=datetime.now(UTC),
        session_id=f"session-{batch}" if batch % 2 == 0 else None,
        input={"request": "Book two seats"},
        output="Confirmed",
        release="v1",
        environment="test",
    )
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            kind="TOOL" if j % 2 else "LLM",
            name=f"step-{j}",
            status="OK",
            started_at=trace.started_at,
            input={"prompt": "hello " * 50},
            output={"content": "ok " * 50},
        )
        for j in range(span_count)
    ]
    process_trace.apply_async(args=(trace.model_dump(mode="json"),), queue=queue)


async def main():
    """Verify all commits and the number of distinct targets without contacting any provider."""
    verify_environment()
    args = argparse.ArgumentParser()
    args.add_argument("--batches", type=int, default=30)
    args.add_argument("--spans", type=int, nargs="+", default=[0, 1, 5, 12])
    args.add_argument("--queue", default="miner-ingestion-test")
    args.add_argument(
        "--baseline", action="store_true", help="Expect the task from the original checkout with no Miner writes."
    )
    opts = args.parse_args()
    if (
        settings.CELERY_TASK_ALWAYS_EAGER
        or settings.REDIS_DB != 14
        or not re.fullmatch("miner-[a-z0-9-]+", opts.queue)
        or not 1 <= opts.batches <= 1000
        or any(not 0 <= s <= 64 for s in opts.spans)
    ):
        args.error("Use non-eager test Celery, Redis DB 14 and a separate miner-* queue.")
    try:
        for span_count in opts.spans:
            project = await new_project("trace-worker")
            n = opts.batches * 4
            start = time.perf_counter()
            for i in range(n):
                send(project, i // 4, span_count, opts.queue)
            async with asyncio.timeout(120):
                while True:
                    async with sessions() as db:
                        total = await db.scalar(
                            select(func.count()).select_from(TraceModel).where(TraceModel.project_id == project)
                        )
                        if total == n:
                            break
                    await asyncio.sleep(0.05)
            elapsed = time.perf_counter() - start
            async with sessions() as db:
                nodes = await db.execute(
                    select(Target.kind, func.count(), func.sum(Target.generation))
                    .where(Target.project_id == project)
                    .group_by(Target.kind)
                )
                targets = {kind: (count, int(generation)) for kind, count, generation in nodes}
                expected = (
                    {}
                    if opts.baseline
                    else {
                        "trace": (n, n),
                        "session": ((opts.batches + 1) // 2, 4 * ((opts.batches + 1) // 2)),
                    }
                )
                assert targets == expected, targets
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(SpanModel)
                        .join(TraceModel)
                        .where(TraceModel.project_id == project)
                    )
                    == span_count * n
                )
            print(
                json.dumps(
                    dict(
                        spans=span_count,
                        targets=targets,
                        seconds=round(elapsed, 2),
                        traces_per_second=round(n / elapsed, 1),
                    )
                ),
                flush=True,
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

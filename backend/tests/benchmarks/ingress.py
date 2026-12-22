"""Measure queue wait and commit time through a real, test-only Celery prefork pool.

The fleet harness starts this file as a separate program. This lets a trusted
baseline checkout import its own app and task code with the same interpreter.
Every message has a synthetic sequence number. Timing files contain only
integers, disappear on exit and require no extra Redis or database writes.
"""

from __future__ import annotations

import asyncio
import os
import re
import struct
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

# One O_APPEND write per task across the children. Monotonic time has a
# common reference across these processes on the same host.
_SAMPLE = struct.Struct("!QQQ")


class Ingress:
    """Read an exact batch of completions and check for gaps and duplicate work."""

    def __init__(self, child, queue: str, path: Path):
        self.child = child
        self.queue = queue
        self.path = path
        self.offset = 0

    async def completed(self, first: int, count: int) -> tuple[list[float], list[float], list[float]]:
        """End to end, broker wait (including serialization), and task time in ms."""
        size = count * _SAMPLE.size
        async with asyncio.timeout(120):
            while self.path.stat().st_size < self.offset + size:
                if self.child.returncode is not None:
                    raise RuntimeError("Test trace worker exited")
                await asyncio.sleep(0.01)
        with self.path.open("rb") as f:
            f.seek(self.offset)
            rows = list(_SAMPLE.iter_unpack(f.read(size)))
        self.offset += size
        if sorted(i for i, _, _ in rows) != list(range(first, first + count)):
            raise AssertionError("Missing, duplicate or failed Celery trace")
        return (
            [(q + t) / 1e6 for _, q, t in rows],
            [q / 1e6 for _, q, _ in rows],
            [t / 1e6 for _, _, t in rows],
        )


@asynccontextmanager
async def trace_pool(concurrency: int, baseline: str | None = None):
    """Own exactly one temporary worker, using a new test queue and test Redis DB 14."""
    if not concurrency:
        yield None
        return
    from tests.benchmarks.miner import settings, verify_environment

    verify_environment()
    if settings.CELERY_TASK_ALWAYS_EAGER or settings.REDIS_DB != 14 or not 1 <= concurrency <= 12:
        raise ValueError("Set REDIS_DB=14 and CELERY_TASK_ALWAYS_EAGER=false for --prefork.")
    backend = Path(baseline).resolve() / "backend" if baseline else Path(__file__).resolve().parents[2]
    if not (backend / "app/infrastructure/queue/tasks.py").is_file():
        raise ValueError("Expected a trusted backend checkout")
    queue = "miner-fleet-" + uuid4().hex
    with tempfile.TemporaryDirectory(prefix="pp-miner-ingress-") as root:
        output = Path(root) / "samples"
        output.touch()
        env = {
            **os.environ,
            "APP_ENV": "test",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": "5433",
            "POSTGRES_DB": "pandaprobe_test_db",
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": "6380",
            "REDIS_DB": "14",
            "GEMINI_API_KEY": "",
            "MINER_DIGEST_KEY": "",
            "CELERY_TASK_ALWAYS_EAGER": "false",
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "POSTHOG_API_KEY": "",
            "STRIPE_SECRET_KEY": "",
            "ATTIO_API_KEY": "",
            "RESEND_API_KEY": "",
            "LOG_DIR": root,
            "LOG_LEVEL": "WARNING",
            "WORKER_HEARTBEAT_PATH": str(Path(root) / "beat"),
        }
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).resolve()),
            queue,
            str(concurrency),
            root,
            cwd=backend,
            env=env,
        )
        probe = Ingress(child, queue, output)
        try:
            async with asyncio.timeout(60):
                while not (Path(root) / "ready").is_file():
                    if child.returncode is not None:
                        raise RuntimeError("Test trace worker failed to start")
                    await asyncio.sleep(0.1)
            yield probe
            if output.stat().st_size != probe.offset:
                raise AssertionError("Unexpected extra task completions")
        finally:
            if child.returncode is None:
                child.terminate()  # Celery handles TERM as a warm shutdown.
            if await asyncio.wait_for(child.wait(), timeout=45) != 0:
                raise RuntimeError("Test trace worker exited uncleanly")


def run_worker(queue: str, concurrency: str, root: str):
    """Start only the synthetic trace queue on an explicitly isolated database."""
    if not re.fullmatch(r"miner-fleet-[0-9a-f]{32}", queue) or not 1 <= int(concurrency) <= 12:
        raise SystemExit("Use tests.benchmarks.fleet --prefork")
    sys.path.insert(0, str(Path.cwd()))
    from celery.signals import task_postrun, task_prerun, worker_ready

    from app.registry.settings import settings

    if not (
        settings.APP_ENV.value == "test"
        and settings.POSTGRES_HOST == "127.0.0.1"
        and settings.POSTGRES_PORT == 5433
        and settings.POSTGRES_DB == "pandaprobe_test_db"
        and settings.REDIS_HOST == "127.0.0.1"
        and settings.REDIS_PORT == 6380
        and settings.REDIS_DB == 14
        and not settings.CELERY_TASK_ALWAYS_EAGER
        and not getattr(settings, "GEMINI_API_KEY", "")
    ):
        raise SystemExit("Expected isolated test services and an empty Gemini key")
    from app.infrastructure.queue.celery_app import celery

    stream = os.open(Path(root) / "samples", os.O_APPEND | os.O_WRONLY)

    @worker_ready.connect(weak=False)
    def ready(**kwargs):
        (Path(root) / "ready").touch()

    @task_prerun.connect(weak=False)
    def started(sender, **kwargs):
        sender.request.bench_start = time.monotonic_ns()

    @task_postrun.connect(weak=False)
    def completed(sender, state, **kwargs):
        end = time.monotonic_ns()
        start = sender.request.bench_start
        headers = sender.request.headers
        token = headers["bench_row"] if state == "SUCCESS" and sender.name == "process_trace" else 2**64 - 1
        os.write(stream, _SAMPLE.pack(token, start - headers["bench_sent"], end - start))

    celery.worker_main(
        [
            "worker",
            "--loglevel=WARNING",
            "--pool=prefork",
            "--concurrency=" + concurrency,
            "-n",
            queue + "@localhost",
            "--queues",
            queue,
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
        ]
    )


if __name__ == "__main__":
    run_worker(*sys.argv[1:])

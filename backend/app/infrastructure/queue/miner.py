"""Bounded async Miner process. Start with python -m app.infrastructure.queue.miner."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TYPE_CHECKING
from uuid import UUID

import redis.asyncio as redis
from sqlalchemy import text

from app.core.miner.health import account_forecast, activity
from app.infrastructure.db.engine import async_session_factory, engine
from app.infrastructure.db.repositories.miner_grouping_repo import reclassify
from app.infrastructure.db.repositories.miner_maintenance_repo import (
    compact_attempts,
    dispatch_history,
    repair_rollups,
    reset_limits,
)
from app.infrastructure.db.repositories.miner_telemetry_repo import database_health, detection_page
from app.infrastructure.db.repositories.miner_work_repo import MinerWorkRepository
from app.infrastructure.redis.miner import PREFIX, RateLimiter
from app.infrastructure.redis.miner_health import DispatchState, pulse
from app.logging import logger
from app.registry.settings import settings

if TYPE_CHECKING:
    from app.services.miner_worker_service import MinerWorker

_PULSE_SECONDS = 15
_STALE_SECONDS = 90


@dataclass(slots=True)
class _Progress:
    """Check this replica's dispatch heartbeat and progress across all evaluation slots."""

    last_heartbeat: float | None = None
    stopping: bool = False
    worker: MinerWorker | None = None

    def slots_stalled(self) -> bool:
        """Read one timestamp without inspecting asyncio tasks from the HTTP thread."""
        since = self.worker.slots_full_since if self.worker is not None else None
        return since is not None and time.monotonic() - since >= settings.MINER_WORKER_STALL_GRACE_SECONDS

    def status(self) -> tuple[int, bytes]:
        """Idle and busy workers both refresh their heartbeat on successful polls."""
        if self.stopping:
            return 503, b"stopping"
        if self.last_heartbeat is None:
            return 503, b"starting"
        if time.monotonic() - self.last_heartbeat >= _STALE_SECONDS:
            return 503, b"dispatch loop stalled"
        if self.slots_stalled():
            return 503, b"all evaluation slots stalled"
        return 200, b"ok"


@contextmanager
def _health_server(progress: _Progress, port: int) -> Iterator[int]:
    """Serve the Cloud Run probe independently of the event loop, within this worker process."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_error(404)
                return
            status, body = progress.status()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    with ThreadingHTTPServer(("0.0.0.0", port), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.1,), name="miner-health", daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


async def report_health(limiter: RateLimiter | None = None) -> None:
    """Emit operator-only cost and capacity signals. Unknown usage stays separate from zero cost."""
    async with async_session_factory.begin() as db:
        await db.execute(text("SET LOCAL statement_timeout = '15s'"))
        metrics = (
            (
                await db.execute(
                    text("""
          SELECT u.kind, a.model, a.bundle, a.price_revision,
          least(11,greatest(0,floor(extract(epoch FROM now()-a.created_at)/300)))::int AS "window",
          count(*) attempts, count(*) FILTER(WHERE a.retry) retries,
          sum(a.estimated_tokens) estimated_tokens, sum(a.input_tokens) input_tokens,
          count(*) FILTER(WHERE a.outcome='published') settlements,
          count(*) FILTER(WHERE a.input_tokens IS NULL AND
              (a.outcome!='dispatched' OR a.created_at<now()-interval '3 minutes')) unknown_usage,
          count(*) FILTER(WHERE a.outcome='superseded') superseded,
          count(*) FILTER(WHERE a.outcome IN ('timeout','provider_unavailable','rate_limit')) transient_errors,
          sum(a.cost_nano_usd) nano_usd,
          sum(a.cost_nano_usd) FILTER(WHERE a.outcome!='published') unbilled_nano_usd,
          percentile_cont(0.95) WITHIN GROUP(ORDER BY a.input_tokens) input_p95,
          percentile_cont(0.95) WITHIN GROUP(ORDER BY a.latency_ms) latency_p95
          FROM decision_eval_attempts a JOIN decision_eval_usage u USING(project_id,scan_id)
          WHERE a.created_at>=now()-interval '1 hour' GROUP BY 1,2,3,4,5
        """)
                )
            )
            .mappings()
            .all()
        )
        queue = (
            (
                await db.execute(
                    text("""
          SELECT origin,count(*) AS depth, count(*) FILTER(WHERE lease IS NOT NULL) AS leased,
          extract(epoch from now()-min(due_at))::int AS oldest_due_seconds,
          count(*) FILTER(WHERE expires_at<now()) AS expired_leases
          FROM miner_targets WHERE due_at<=now() GROUP BY origin
        """)
                )
            )
            .mappings()
            .all()
        )
    summaries = activity(metrics)
    for group in summaries:
        report = logger.warning if group["alerts"] else logger.info
        report("miner_provider_health", **group)
    statement = account_forecast(
        settings.MINER_PROVIDER_STATEMENT, datetime.now(UTC), sum(s["hourly_usd"] for s in summaries)
    )
    if summaries or settings.MINER_PROVIDER_STATEMENT:
        log = logger.warning if statement["status"] in ("stale", "exhaustion_forecast") else logger.info
        log("miner_provider_account", **statement, incomplete_usage=any(s["unknown_usage"] for s in summaries))
    if limiter:
        capacity = await limiter.capacity()
        log = logger.warning if capacity["circuit_ms"] or capacity["rate_percent"] < 100 else logger.info
        log("miner_provider_capacity", **capacity)
    for row in queue:
        log = logger.warning if row["oldest_due_seconds"] > 180 or row["expired_leases"] else logger.info
        log("miner_queue_health", **dict(row))

    after = None
    cursor_key = PREFIX + "monitor:after"
    if limiter and (cursor := await limiter.client.get(cursor_key)):
        try:
            after = UUID(cursor.decode() if isinstance(cursor, bytes) else cursor)
        except ValueError:
            pass
    async with async_session_factory.begin() as db:
        await db.execute(text("SET LOCAL statement_timeout = '3s'"))
        pressure = await database_health(db)
        following, page = await detection_page(db, after)
    logger.info("miner_database_health", **pressure)
    for item in page:
        log = logger.warning if item["alerts"] else logger.info
        log("miner_detection_health", **item)
    if limiter:
        if following:
            await limiter.client.set(cursor_key, str(following), ex=3600)
        else:
            await limiter.client.delete(cursor_key)


def readiness() -> DispatchState:
    """Check only this worker's configuration. API containers do not need a Gemini key."""
    # Unconfigured installations still run maintenance without a model client.
    if not settings.GEMINI_API_KEY.strip() or not settings.miner_digest_ready():
        return "configuration_error"
    from app.infrastructure.llm.decisions import DecisionError, check_configuration

    try:
        check_configuration(settings.EVAL_DECISION_MODEL)
    except DecisionError:
        return "configuration_error"
    return "ready"


async def _sleep(stop: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        pass


async def _monitor(stop: asyncio.Event, limiter: RateLimiter) -> None:
    """Run the fleet-wide sample at most once a minute, outside the hot dispatch loop."""
    while not stop.is_set():
        try:
            if await limiter.client.set(PREFIX + "monitor", 1, ex=59, nx=True):
                await report_health(limiter)
        except Exception as exc:
            logger.warning("miner_telemetry_unavailable", error=type(exc).__name__)
        await _sleep(stop, 60)


async def _housekeeping(stop: asyncio.Event, work: MinerWorkRepository) -> None:
    """Bound each pass. A projection or archival failure cannot block live dispatch."""
    maintenance = 0
    while not stop.is_set():
        delay = 5
        try:
            now = time.monotonic()
            if now >= maintenance:
                maintenance = now + 10
                await work.recover(32)
                async with async_session_factory.begin() as db:
                    await reset_limits(db)
                async with async_session_factory.begin() as db:
                    await dispatch_history(db)
                async with async_session_factory.begin() as db:
                    await compact_attempts(db)
                await repair_rollups(async_session_factory, 8)
            async with async_session_factory.begin() as db:
                if await reclassify(db):
                    delay = 0.1
        except Exception as exc:
            logger.warning("miner_maintenance_interrupted", error=type(exc).__name__)
        await _sleep(stop, delay)


def restrict_provider_logging() -> None:
    """Keep SDK debug logs out of the dedicated process, including on errors."""
    import litellm

    litellm.turn_off_message_logging = True
    litellm.redact_messages_in_exceptions = True
    litellm.log_raw_request_response = False
    logging.getLogger("LiteLLM").setLevel(logging.CRITICAL)


async def run() -> None:
    """Start maintenance on every installation and dispatch only from a configured worker."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    worker = None
    progress = _Progress()

    def shutdown():
        progress.stopping = True
        if worker is not None:
            worker.stopping = True
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown)

    if settings.MINER_WORKER_CONCURRENCY < 1 or settings.MINER_LEASE_SECONDS <= settings.MINER_TIMEOUT_SECONDS + 2:
        raise RuntimeError("Check Miner concurrency and lease duration.")

    async with (
        redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_timeout=3, socket_connect_timeout=3
        ) as client,
        AsyncExitStack() as resources,
    ):
        resources.push_async_callback(engine.dispose)
        if port := os.environ.get("PORT"):
            resources.enter_context(_health_server(progress, int(port)))
        limiter = RateLimiter(client)
        state = readiness()
        if state == "ready":
            import litellm

            from app.infrastructure.llm import LLMEngine
            from app.services.miner_worker_service import MinerWorker

            restrict_provider_logging()
            resources.push_async_callback(litellm.close_litellm_async_clients)
            worker = MinerWorker(async_session_factory, limiter, provider=LLMEngine().decide)
            progress.worker = worker
            work = worker.work
            logger.info("miner_worker_ready", concurrency=settings.MINER_WORKER_CONCURRENCY)
        else:
            work = MinerWorkRepository(async_session_factory)
            logger.warning("miner_dispatch_unavailable", reason=state)
        async with asyncio.TaskGroup() as group:
            group.create_task(_monitor(stop, limiter))
            group.create_task(_housekeeping(stop, work))
            while not stop.is_set():
                try:
                    count = await worker.fill_slots(group) if worker is not None else 0
                    last = progress.last_heartbeat
                    if not stop.is_set() and (last is None or time.monotonic() - last >= _PULSE_SECONDS):
                        if worker is None:
                            async with async_session_factory.begin() as db:
                                await db.execute(text("SELECT 1"))
                        # A responsive scheduler cannot advertise a stalled replica as available.
                        if not progress.slots_stalled():
                            await pulse(client, state)
                        progress.last_heartbeat = time.monotonic()
                    if not count:
                        await _sleep(stop, worker.idle_delay if worker is not None else _PULSE_SECONDS)
                except Exception as exc:
                    logger.error("miner_loop_error", error=type(exc).__name__)
                    await _sleep(stop, 5)


if __name__ == "__main__":
    asyncio.run(run())
